"""公開照片集與其設定。"""

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import Response

from app import config, schemas, site_settings, thumbnails, web

logger = logging.getLogger(__name__)
router = APIRouter()

gallery_list_cache: List[Any] = []  # [monotonic 時間, 檔名列表]；空 list 表示無快取


def scan_incoming_names() -> List[str]:
    paths = []
    for p in config.INCOMING_DIR.iterdir():
        if p.suffix.lower() in config.SUPPORTED_IMAGE_FORMATS:
            try:
                paths.append((p.name, p.stat().st_mtime))
            except (FileNotFoundError, OSError):
                pass
    paths.sort(key=lambda x: x[1], reverse=True)
    return [n for n, _ in paths]


@router.get("/api/gallery", tags=["Public"], summary="公開照片集列表")
async def get_gallery_list() -> Dict[str, Any]:
    gallery_cfg = site_settings.load_gallery_config()
    enabled = gallery_cfg.get("enabled", False)
    wm_text = gallery_cfg.get("watermark_text") or config.GALLERY_CONFIG_DEFAULTS["watermark_text"]
    wm_version = thumbnails.wm_version(wm_text)
    if not enabled:
        return {"enabled": False, "photos": [], "count": 0, "wm_version": wm_version}
    try:
        now = time.monotonic()
        cached = gallery_list_cache
        if cached and now - cached[0] < config.GALLERY_LIST_TTL:
            names = cached[1]
        else:
            names = await asyncio.get_running_loop().run_in_executor(None, scan_incoming_names)
            gallery_list_cache[:] = [now, names]
        return {"enabled": True, "photos": list(names), "count": len(names), "wm_version": wm_version}
    except Exception:
        logger.exception("公開 Gallery 列表讀取失敗")
        raise HTTPException(status_code=503, detail="目前無法取得照片列表")


@router.get("/api/gallery/thumb/{filename}", tags=["Public"], summary="公開照片縮圖（含浮水印）")
async def get_gallery_thumb_public(filename: str, request: Request = None) -> Response:
    if not site_settings.load_gallery_config().get("enabled", False):
        raise HTTPException(status_code=404, detail="公開照片集未啟用")
    if not web.validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    src_path = config.INCOMING_DIR / filename
    if not src_path.exists():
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


@router.post(f"{config.API_ADMIN_PREFIX}/gallery-settings", tags=["Gallery"])
async def update_gallery_settings(
    request: schemas.GallerySettingsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_auth(pb_session)
    wm_text = request.watermark_text.strip()[:40] or config.GALLERY_CONFIG_DEFAULTS["watermark_text"]
    current = site_settings.load_gallery_config()
    watermark_changed = current.get("watermark_text") != wm_text
    data = {"enabled": request.enabled, "watermark_text": wm_text}
    site_settings.save_gallery_config(data)
    if watermark_changed:
        thumbnails.invalidate_public_thumbs()
    return {"message": "Gallery 設定已儲存"}
