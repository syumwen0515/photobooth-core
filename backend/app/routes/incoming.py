"""拍攝照片的列表、上傳與刪除。"""

import asyncio
import logging
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Cookie, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response

from app import config, photo_metadata, pickup_codes, realtime, schemas, thumbnails, web
from app.routes import gallery

logger = logging.getLogger(__name__)
router = APIRouter()


def _filter_incoming_names(names: List[str], query: str) -> List[str]:
    """依取件碼（忽略大小寫、空白與連字號）或檔名片段篩選。"""
    needle = query.strip().lower()
    if not needle:
        return names
    code_needle = re.sub(r"[\s\-]", "", needle).upper()
    result = []
    for name in names:
        code = pickup_codes.code_by_file.get(name) or ""
        if (code_needle and code_needle in code) or needle in name.lower():
            result.append(name)
    return result


@router.get(f"{config.API_ADMIN_PREFIX}/incoming", tags=["Incoming"])
async def list_incoming(
    page: int = Query(1, ge=1, le=1_000_000),
    page_size: int = Query(config.INCOMING_PAGE_SIZE_DEFAULT, ge=1, le=config.INCOMING_PAGE_SIZE_MAX),
    q: str = Query("", max_length=64),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """分頁列出照片（新到舊）。count = 符合條件的總數，total = 全部照片數。"""
    web.require_auth(pb_session)
    try:
        names = await asyncio.get_running_loop().run_in_executor(None, gallery.scan_incoming_names)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"無法取得照片列表: {e}")
    total = len(names)
    matched = _filter_incoming_names(names, q)
    count = len(matched)
    pages = max(1, -(-count // page_size))
    page = min(page, pages)
    start = (page - 1) * page_size
    photos = [{"filename": n, "code": pickup_codes.code_by_file.get(n)} for n in matched[start:start + page_size]]
    return {
        "photos": photos,
        "count": count,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
    }


@router.get(f"{config.API_ADMIN_PREFIX}/incoming/thumb/{{filename}}", tags=["Incoming"])
async def get_incoming_thumb(
    filename: str,
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    web.require_auth(pb_session)
    if not web.validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    src_path = config.INCOMING_DIR / filename
    if not src_path.exists():
        raise HTTPException(status_code=404, detail=f"找不到照片: {filename}")
    try:
        src_path.resolve().relative_to(config.INCOMING_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="路徑驗證失敗")

    fmt = config.WEBP_FORMAT if config.WEBP_MEDIA_TYPE in request.headers.get("accept", "") else config.JPEG_FORMAT
    extension = config.WEBP_EXTENSION if fmt == config.WEBP_FORMAT else config.JPEG_EXTENSION
    thumb_path = config.THUMB_DIR / f"{filename}.thumb{extension}"
    if not thumb_path.exists():
        try:
            await thumbnails.ensure_thumb(thumb_path, thumbnails.generate_thumbnail, src_path, thumb_path, fmt)
        except Exception as e:
            logger.error(f"縮圖生成失敗 {filename}: {e}")
            raise HTTPException(status_code=500, detail="縮圖生成失敗")

    return thumbnails.cached_file_response(
        thumb_path,
        request,
        config.WEBP_MEDIA_TYPE if fmt == config.WEBP_FORMAT else config.JPEG_MEDIA_TYPE,
        config.THUMB_CACHE_CONTROL,
    )


@router.delete(f"{config.API_ADMIN_PREFIX}/incoming/{{filename}}", tags=["Incoming"])
async def delete_incoming(filename: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    if not web.validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    file_path = config.INCOMING_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"找不到照片: {filename}")
    try:
        file_path.resolve().relative_to(config.INCOMING_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="檔案路徑驗證失敗")
    file_path.unlink()
    realtime.photo_announcer.forget(filename)
    for thumb_path in (
        config.THUMB_DIR / f"{filename}.thumb{config.WEBP_EXTENSION}",
        config.THUMB_DIR / f"{filename}.thumb{config.JPEG_EXTENSION}",
    ):
        if thumb_path.exists():
            thumb_path.unlink()
    for fmt in (config.WEBP_FORMAT, config.JPEG_FORMAT):
        pub_thumb = thumbnails.pub_thumb_path(filename, fmt)
        if pub_thumb.exists():
            pub_thumb.unlink()
    gallery.gallery_list_cache.clear()
    if filename in pickup_codes.code_by_file:
        code = pickup_codes.code_by_file.pop(filename)
        pickup_codes.code_to_file.pop(code, None)
        pickup_codes.save_photo_codes()
    return {"message": f"已刪除 {filename}", "filename": filename}


@router.delete(f"{config.API_ADMIN_PREFIX}/incoming", tags=["Incoming"])
async def clear_incoming(
    body: Optional[schemas.PasswordConfirmRequest] = None, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    # 一次刪除所有照片與取件碼且無法復原：與備份還原一樣再次確認密碼
    username = web.require_auth(pb_session)
    await web.confirm_password(username, body.password if body else None)
    deleted, errors = [], []
    for p in config.INCOMING_DIR.iterdir():
        if p.suffix.lower() in config.SUPPORTED_IMAGE_FORMATS:
            try:
                p.unlink()
                realtime.photo_announcer.forget(p.name)
                deleted.append(p.name)
                for thumb_path in [
                    config.THUMB_DIR / f"{p.name}.thumb{config.WEBP_EXTENSION}",
                    config.THUMB_DIR / f"{p.name}.thumb{config.JPEG_EXTENSION}",
                ]:
                    if thumb_path.exists():
                        thumb_path.unlink()
                for fmt in (config.WEBP_FORMAT, config.JPEG_FORMAT):
                    pub_thumb = thumbnails.pub_thumb_path(p.name, fmt)
                    if pub_thumb.exists():
                        pub_thumb.unlink()
                if p.name in pickup_codes.code_by_file:
                    code = pickup_codes.code_by_file.pop(p.name)
                    pickup_codes.code_to_file.pop(code, None)
            except Exception as e:
                errors.append(f"{p.name}: {e}")
    gallery.gallery_list_cache.clear()
    if deleted:
        pickup_codes.save_photo_codes()
    logger.warning("⚠ %s 清空了所有照片（%d 張）", username, len(deleted))
    return {"deleted": deleted, "errors": errors, "count": len(deleted)}


@router.post(f"{config.API_ADMIN_PREFIX}/upload-incoming", tags=["Incoming"])
async def upload_incoming(
    file: UploadFile = File(...),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    web.require_auth(pb_session)
    if not file.filename:
        raise HTTPException(status_code=400, detail="檔案名稱為空")
    ext = Path(file.filename).suffix.lower()
    if ext not in config.SUPPORTED_IMAGE_FORMATS:
        raise HTTPException(status_code=400, detail=f"不支援的格式（{ext}）")
    content = await web.read_upload_limited(file, config.MAX_FILE_SIZE_BYTES, "檔案超過 50MB 限制")
    loop = asyncio.get_running_loop()
    if not await loop.run_in_executor(None, photo_metadata.is_supported_photo, content):
        raise HTTPException(status_code=400, detail="檔案不是有效的 JPG／PNG 照片")
    raw_stem = re.sub(r'[^\w\-]', '', Path(file.filename).stem)[:32] or 'photo'
    ts = int(time.time() * 1000)
    safe_name = f"{ts}_{raw_stem}{ext}"
    dest = config.INCOMING_DIR / safe_name
    suffix = 0
    while dest.exists():
        suffix += 1
        safe_name = f"{ts}_{raw_stem}_{suffix}{ext}"
        dest = config.INCOMING_DIR / safe_name
    try:
        await loop.run_in_executor(None, dest.write_bytes, content)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"儲存失敗: {e}")
    code = pickup_codes.assign_code(safe_name)
    await realtime.photo_announcer.announce(safe_name, code)
    logger.info(f"✓ 管理員上傳照片: {safe_name}")
    return {"filename": safe_name, "code": code}


@router.post(f"{config.API_ADMIN_PREFIX}/open-incoming-folder", tags=["Incoming"])
async def open_incoming_folder(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    # 使用 TCP 連線來源 IP（不信任可被偽造的 Host header），防止 ngrok 環境下的 Host 偽造
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="此功能僅限本機存取")
    folder = config.INCOMING_DIR.resolve()
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", str(folder)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
        return {"message": "已開啟資料夾", "path": str(folder)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"無法開啟資料夾: {e}")
