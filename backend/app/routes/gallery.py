"""公開相簿與其設定。"""

import asyncio
import logging
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from app import (
    app_state, auth, config, photo_library, rate_limits, request_security, schemas, site_settings, step_up, thumbnails, web,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api/gallery", tags=["Public"], summary="公開相簿列表")
async def get_gallery_list(
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(config.GALLERY_PAGE_SIZE, ge=1, le=config.GALLERY_PAGE_MAX),
) -> Dict[str, Any]:
    """新的在前，一次一批；count 是全部公開照片的張數。"""
    if not rate_limits.check_gallery_rate_limit(request_security.get_client_ip(request)):
        raise HTTPException(
            status_code=429, detail="請求過於頻繁，請稍後再試",
            headers={"Retry-After": str(config.PUBLIC_RATE_WINDOW)},
        )
    gallery_cfg = site_settings.load_gallery_config()
    enabled = gallery_cfg.get("enabled", False)
    wm_text = gallery_cfg.get("watermark_text") or config.GALLERY_CONFIG_DEFAULTS["watermark_text"]
    wm_version = thumbnails.wm_version(wm_text)
    if not enabled:
        return {"enabled": False, "photos": [], "count": 0, "wm_version": wm_version}
    try:
        now = time.monotonic()
        cached = photo_library.gallery_list_cache
        if cached and now - cached[0] < config.GALLERY_LIST_TTL:
            names = cached[1]
        else:
            names = await asyncio.get_running_loop().run_in_executor(None, photo_library.scan_incoming_names)
            photo_library.gallery_list_cache[:] = [now, names]
        hidden = site_settings.load_gallery_hidden()
        names = [name for name in names if name not in hidden]
        return {"enabled": True, "photos": names[offset:offset + limit], "count": len(names), "wm_version": wm_version}
    except Exception:
        logger.exception("公開 Gallery 列表讀取失敗")
        raise HTTPException(status_code=503, detail="目前無法取得照片列表")


@router.get("/api/gallery/thumb/{filename}", tags=["Public"], summary="公開照片縮圖（含浮水印）")
async def get_gallery_thumb_public(filename: str, request: Request = None) -> Response:
    if not site_settings.load_gallery_config().get("enabled", False):
        raise HTTPException(status_code=404, detail="公開相簿未啟用")
    if not web.validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    src_path = config.INCOMING_DIR / filename
    try:
        hidden = filename in site_settings.load_gallery_hidden()
    except (OSError, ValueError, RuntimeError):
        logger.exception("公開相簿隱藏清單無法讀取")
        raise HTTPException(status_code=503, detail="目前無法取得照片")
    # 隱藏的照片與不存在的照片回應相同
    if hidden or not src_path.exists():
        raise HTTPException(status_code=404, detail="找不到照片")
    try:
        src_path.resolve().relative_to(config.INCOMING_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="路徑驗證失敗")
    # 以 hash 命名快取，避免中文/特殊字元檔名在不同 OS 的相容問題
    accept = request.headers.get("accept", "") if request else config.WEBP_MEDIA_TYPE
    fmt = config.WEBP_FORMAT if config.WEBP_MEDIA_TYPE in accept else config.JPEG_FORMAT
    thumb_path = thumbnails.pub_thumb_path(filename, fmt)
    if not thumb_path.exists():
        try:
            gallery_cfg = site_settings.load_gallery_config()
            wm_text = gallery_cfg.get("watermark_text") or config.GALLERY_CONFIG_DEFAULTS["watermark_text"]
            await thumbnails.ensure_thumb(
                thumb_path, thumbnails.generate_public_thumbnail, src_path, thumb_path, wm_text, fmt,
            )
        except Exception as e:
            logger.error(f"公開縮圖生成失敗 {filename}: {e}")
            raise HTTPException(status_code=500, detail="縮圖生成失敗")
    return thumbnails.cached_file_response(
        thumb_path,
        request,
        config.WEBP_MEDIA_TYPE if fmt == config.WEBP_FORMAT else config.JPEG_MEDIA_TYPE,
        config.THUMB_CACHE_CONTROL,
    )


@router.get(f"{config.API_ADMIN_PREFIX}/gallery-settings", tags=["Gallery"])
async def get_gallery_settings(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    return site_settings.load_gallery_config()


def _opens_gallery(request: schemas.GallerySettingsRequest) -> bool:
    return request.enabled and not site_settings.load_gallery_config().get("enabled", False)


@router.post(f"{config.API_ADMIN_PREFIX}/gallery-settings", tags=["Gallery"])
async def update_gallery_settings(
    request: schemas.GallerySettingsRequest,
    pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, str]:
    """由關閉改為開啟會公開所有照片：僅 admin，每次再次驗證。關閉與修改浮水印任何帳號都可以。"""
    username = web.require_auth(pb_session)
    wm_text = web.check_length("浮水印文字", request.watermark_text.strip(), config.GALLERY_WATERMARK_MAX_LENGTH) \
        or config.GALLERY_CONFIG_DEFAULTS["watermark_text"]
    opening = _opens_gallery(request)
    if opening:
        web.require_super_admin(pb_session, "僅 admin 可開啟公開相簿")
        permit = await verification.confirm(request.password, request.code)
    else:
        permit = auth.SessionPermit(pb_session)
    async with web.sensitive_change(permit):
        if not opening and _opens_gallery(request):
            raise HTTPException(status_code=409, detail="公開相簿剛剛被關閉，請重新整理後再修改")
        watermark_changed = site_settings.load_gallery_config().get("watermark_text") != wm_text
        site_settings.save_gallery_config({"enabled": request.enabled, "watermark_text": wm_text})
    app_state.audit_note(enabled=request.enabled)
    if opening:
        logger.warning("⚠ %s 開啟了公開相簿", username)
    if watermark_changed:
        thumbnails.invalidate_public_thumbs()
    return {"message": "公開相簿設定已儲存"}
