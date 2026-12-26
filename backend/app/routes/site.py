"""網站外觀與內容：圖示、底圖、首頁文字、公告與字型。"""

import asyncio
import hashlib
import io
import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image, ImageOps
from fastapi import APIRouter, Cookie, File, HTTPException, UploadFile

from app import config, photo_metadata, schemas, site_settings, web
from app.persistence import atomic_write_bytes

logger = logging.getLogger(__name__)
router = APIRouter()


def _validate_favicon(content: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(content), formats=("ICO",)) as icon:
            if icon.format != "ICO":
                return False
            sizes = icon.ico.sizes()
            if not sizes or any(
                width > config.MAX_FAVICON_DIMENSION or height > config.MAX_FAVICON_DIMENSION
                for width, height in sizes
            ):
                return False
            for size in sizes:
                icon.ico.getimage(size).load()
            return True
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, OSError, SyntaxError, ValueError):
        return False


def _png_to_ico(content: bytes) -> bytes:
    """PNG 轉成多尺寸 ICO；不是正方形時補透明邊，不裁掉內容。"""
    with Image.open(io.BytesIO(content), formats=("PNG",)) as source:
        if max(source.size) > config.MAX_FAVICON_PNG_DIMENSION:
            raise ValueError(f"圖片太大，邊長上限 {config.MAX_FAVICON_PNG_DIMENSION} 像素")
        image = source.convert("RGBA")
    side = max(config.FAVICON_ICO_SIZES)
    image = ImageOps.pad(image, (side, side), Image.LANCZOS, color=(0, 0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, "ICO", sizes=[(size, size) for size in config.FAVICON_ICO_SIZES])
    return buffer.getvalue()


@router.post(config.ADMIN_FAVICON_ROUTE, tags=["Favicon"])
async def upload_favicon(
    file: UploadFile = File(...),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_auth(pb_session)
    if not file.filename:
        raise HTTPException(status_code=400, detail="請選擇檔案")
    ext = Path(file.filename).suffix.lower()
    if ext not in config.FAVICON_UPLOAD_EXTENSIONS:
        raise HTTPException(status_code=400, detail="僅支援 PNG 或 ICO 格式")
    content = await web.read_upload_limited(
        file, config.MAX_FAVICON_SIZE_BYTES, "檔案超過 1MB 限制"
    )
    loop = asyncio.get_running_loop()
    if ext == ".png":
        try:
            content = await loop.run_in_executor(None, _png_to_ico, content)
        except (Image.DecompressionBombError, Image.DecompressionBombWarning, OSError, SyntaxError):
            raise HTTPException(status_code=400, detail="無效的 PNG 圖片")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    elif not await loop.run_in_executor(None, _validate_favicon, content):
        raise HTTPException(status_code=400, detail="無效的 ICO 圖示檔案")
    atomic_write_bytes(config.FAVICON_FILE, content)
    return {"message": "網站圖示已更新"}


@router.delete(config.ADMIN_FAVICON_ROUTE, tags=["Favicon"])
async def delete_favicon(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    try:
        config.FAVICON_FILE.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="尚未上傳網站圖示")
    return {"message": "網站圖示已移除"}


@router.get(config.ADMIN_FAVICON_STATUS_ROUTE, tags=["Favicon"])
async def get_favicon_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    version = web.file_version(config.FAVICON_FILE)
    return {"exists": version is not None, "version": version}


def _process_bg_image(content: bytes) -> tuple[int, int]:
    with photo_metadata.open_image(content, config.BG_IMAGE_FORMATS) as source:
        # JPEG 在解碼時就先縮小（保留 2 倍供下面的縮圖取樣），大圖不會在記憶體裡完整展開。
        # 照片可能依方向資訊轉 90°，用短邊估算，轉正後的寬度仍然足夠
        scale = config.BG_MAX_WIDTH * 2 / min(source.size)
        if scale < 1:
            source.draft("RGB", (math.ceil(source.width * scale), math.ceil(source.height * scale)))
        img = ImageOps.exif_transpose(source).convert("RGB")
    if img.width > config.BG_MAX_WIDTH:
        ratio = config.BG_MAX_WIDTH / img.width
        img = img.resize((config.BG_MAX_WIDTH, int(img.height * ratio)), Image.LANCZOS)
    # 兩種格式都處理完才替換舊圖：客人不會讀到寫到一半的檔案，處理失敗時也保留原本的底圖
    jpeg, webp = io.BytesIO(), io.BytesIO()
    img.save(jpeg, "JPEG", quality=82, optimize=True, progressive=True)
    img.save(webp, "WEBP", quality=78, method=6)
    atomic_write_bytes(config.BG_DIR / "bg.webp", webp.getvalue())
    atomic_write_bytes(config.BG_DIR / "bg.jpg", jpeg.getvalue())
    return img.width, img.height


@router.post(f"{config.API_ADMIN_PREFIX}/upload-bg", tags=["Background"])
async def upload_bg(file: UploadFile = File(...), pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    if not file.filename:
        raise HTTPException(status_code=400, detail="請選擇檔案")
    ext = Path(file.filename).suffix.lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        raise HTTPException(status_code=400, detail="僅支援 JPG / PNG / WebP 格式")
    content = await web.read_upload_limited(file, config.MAX_FILE_SIZE_BYTES, "檔案超過 50MB 限制")
    try:
        loop = asyncio.get_running_loop()
        w, h = await loop.run_in_executor(None, _process_bg_image, content)
        logger.info(f"✓ 首頁底圖已更新 ({w}×{h})")
        return {"message": "底圖上傳成功", "url": f"{config.STATIC_BG_ROUTE}/bg.jpg"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"底圖處理失敗: {e}")
        raise HTTPException(status_code=500, detail="圖片處理失敗")


@router.delete(f"{config.API_ADMIN_PREFIX}/bg", tags=["Background"])
async def delete_bg(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    bg_path = config.BG_DIR / "bg.jpg"
    try:
        bg_path.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="尚未上傳底圖")
    (config.BG_DIR / "bg.webp").unlink(missing_ok=True)
    return {"message": "底圖已刪除"}


@router.get(f"{config.API_ADMIN_PREFIX}/bg-status", tags=["Background"])
async def get_bg_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    bg_path = config.BG_DIR / "bg.jpg"
    version = web.file_version(bg_path)
    return {
        "exists": version is not None,
        "url": f"{config.STATIC_BG_ROUTE}/bg.jpg" if version else None,
        "version": version,
    }


@router.get("/api/index-text", tags=["IndexText"])
async def get_index_text() -> Dict[str, str]:
    return site_settings.load_index_text()


@router.post(f"{config.API_ADMIN_PREFIX}/index-text", tags=["IndexText"])
async def save_index_text(request: schemas.IndexTextRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    if request.font not in config.GOOGLE_FONTS:
        custom_families = {f["family"] for f in site_settings.load_fonts_meta()}
        if request.font not in custom_families:
            raise HTTPException(status_code=400, detail="字型不存在")
    data = {
        **{key: web.check_length(label, getattr(request, key), limit)
           for key, (label, limit) in config.INDEX_TEXT_LIMITS.items()},
        "font": request.font,
        "snow_effect": request.snow_effect or site_settings.load_index_text()["snow_effect"],
    }
    site_settings.save_index_text(data)
    return {"message": "首頁文字設定已儲存"}


@router.get("/api/announcement", tags=["Public"], summary="公開系統公告")
async def get_announcement() -> Dict[str, Any]:
    config = site_settings.load_announcement_config()
    content_html = site_settings.render_announcement_markdown(config["content"]) if config["enabled"] else ""
    # version 隨內容改變：客人關閉後，只有內容更新才會再出現
    version = hashlib.sha256(content_html.encode("utf-8")).hexdigest()[:12]
    return {"enabled": config["enabled"], "content_html": content_html, "version": version}


@router.get(f"{config.API_ADMIN_PREFIX}/announcement-settings", tags=["System"])
async def get_announcement_settings(
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    web.require_auth(pb_session)
    return site_settings.load_announcement_config()


@router.post(f"{config.API_ADMIN_PREFIX}/announcement-settings", tags=["System"])
async def update_announcement_settings(
    request: schemas.AnnouncementSettingsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_auth(pb_session)
    data = {"enabled": request.enabled, "content": request.content}
    site_settings.save_announcement_config(data)
    return {"message": "系統公告設定已儲存"}


@router.get("/api/fonts", tags=["Fonts"])
async def list_fonts_public() -> Dict[str, Any]:
    return {"fonts": site_settings.load_fonts_meta()}


@router.post(f"{config.API_ADMIN_PREFIX}/fonts", tags=["Fonts"])
async def upload_font(files: List[UploadFile] = File(...), pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    if not files:
        raise HTTPException(status_code=400, detail="請選擇字型檔案")
    if len(files) > config.MAX_FONT_UPLOAD_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"單次最多上傳 {config.MAX_FONT_UPLOAD_FILES} 個字型檔案",
        )

    uploaded: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []
    fonts = site_settings.load_fonts_meta()

    for file in files:
        if not file.filename:
            errors.append({"filename": "", "error": "空白檔名"})
            continue
        ext = Path(file.filename).suffix.lower()
        if ext not in config.SUPPORTED_FONT_EXTS:
            errors.append({"filename": file.filename, "error": "僅支援 TTF / OTF / WOFF / WOFF2 格式"})
            continue
        try:
            content = await web.read_upload_limited(file, config.MAX_FONT_SIZE_BYTES, "字型檔案超過 20MB 限制")
        except HTTPException as exc:
            errors.append({"filename": file.filename, "error": str(exc.detail)})
            continue
        if not content.startswith(config.FONT_SIGNATURES[ext]):
            errors.append({"filename": file.filename, "error": "檔案內容不是有效的字型"})
            continue
        raw_stem = Path(file.filename).stem
        safe_family = re.sub(r"[^\w\s\-]", "", raw_stem).strip() or "CustomFont"
        safe_filename = safe_family + ext
        # 首頁用字型名稱選字型，兩個檔案同名就分不出是哪一個（Windows 的檔名也不分大小寫）
        same_name = next((
            f for f in fonts if f["family"].lower() == safe_family.lower() and f["filename"] != safe_filename
        ), None)
        if same_name:
            errors.append({
                "filename": file.filename,
                "error": f"已有同名的字型 {same_name['filename']}，請先刪除它或改檔名後再上傳",
            })
            continue
        (config.FONTS_DIR / safe_filename).write_bytes(content)
        fonts = [f for f in fonts if f["filename"] != safe_filename]
        fonts.append({"family": safe_family, "filename": safe_filename, "format": config.SUPPORTED_FONT_EXTS[ext]})
        uploaded.append({"family": safe_family, "filename": safe_filename})
        logger.info(f"✓ 自訂字型已上傳: {safe_filename}")

    if uploaded:
        site_settings.save_fonts_meta(fonts)

    return {"message": f"上傳完成 ({len(uploaded)}/{len(files)})", "uploaded": uploaded, "errors": errors}


@router.delete(f"{config.API_ADMIN_PREFIX}/fonts/{{filename}}", tags=["Fonts"])
async def delete_font(filename: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    if not web.validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    font_path = config.FONTS_DIR / filename
    try:
        font_path.resolve().relative_to(config.FONTS_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="路徑驗證失敗")
    try:
        font_path.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="找不到字型")
    fonts = [f for f in site_settings.load_fonts_meta() if f["filename"] != filename]
    site_settings.save_fonts_meta(fonts)
    return {"message": f"已刪除字型 {filename}"}
