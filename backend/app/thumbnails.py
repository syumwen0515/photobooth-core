"""縮圖、浮水印與可快取的圖片回應。"""

import asyncio
import functools
import hashlib
import io
import logging
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Optional

from PIL import Image, ImageDraw, ImageFont, ImageOps
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response

from app import config, site_settings, template_store

logger = logging.getLogger(__name__)


def invalidate_public_thumbs() -> None:
    """刪除所有公開縮圖快取（浮水印文字變更後呼叫）。"""
    try:
        for pattern in (f"pub_*{config.WEBP_EXTENSION}", f"pub_*{config.JPEG_EXTENSION}"):
            for p in config.THUMB_DIR.glob(pattern):
                try:
                    p.unlink()
                except OSError:
                    pass
    except Exception as e:
        logger.warning(f"⚠️ 清除公開縮圖快取失敗: {e}")


def _wm_font_id() -> str:
    paths = _wm_font_paths()
    return paths[0] if paths else ""


def wm_version(wm_text: str) -> str:
    return hashlib.md5(f"{wm_text}|{_wm_font_id()}".encode()).hexdigest()[:8]


def sync_wm_font_cache() -> None:
    """浮水印字型改變（例如安裝 CJK 字型）時，清除以舊字型產生的公開縮圖快取。"""
    marker = config.THUMB_DIR / config.WM_FONT_MARKER_NAME
    try:
        config.THUMB_DIR.mkdir(parents=True, exist_ok=True)
        current = _wm_font_id()
        previous = marker.read_text(encoding="utf-8") if marker.exists() else None
        if previous != current:
            invalidate_public_thumbs()
            marker.write_text(current, encoding="utf-8")
    except Exception as e:
        logger.warning(f"⚠️ 同步浮水印字型快取失敗: {e}")


def _etag_matches(request: Optional[Request], etag: str) -> bool:
    if request is None or not etag:
        return False
    header = request.headers.get("if-none-match", "")
    if not header:
        return False
    if header.strip() == "*":
        return True
    candidates = {tag.strip().removeprefix("W/") for tag in header.split(",")}
    return etag in candidates


def cached_file_response(
    path: Path,
    request: Optional[Request],
    media_type: str,
    cache_control: str,
    vary: Optional[str] = "Accept",
) -> Response:
    """回傳檔案；若瀏覽器帶的 If-None-Match 與目前 ETag 相同則回 304，不再傳整張圖。"""
    headers = {"Cache-Control": cache_control}
    if vary:
        headers["Vary"] = vary
    response = FileResponse(str(path), media_type=media_type, headers=headers, stat_result=path.stat())
    etag = response.headers.get("etag", "")
    if _etag_matches(request, etag):
        not_modified = {"ETag": etag, **headers}
        if "last-modified" in response.headers:
            not_modified["Last-Modified"] = response.headers["last-modified"]
        return Response(status_code=304, headers=not_modified)
    return response


def cached_bytes_response(data: bytes, request: Request, media_type: str, cache_control: str) -> Response:
    """回傳已經讀進記憶體的圖片：確認過能不能看之後，送出的內容不會再改變。"""
    headers = {"Cache-Control": cache_control, "Vary": "Accept", "ETag": f'"{hashlib.md5(data).hexdigest()}"'}
    if _etag_matches(request, headers["ETag"]):
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=media_type, headers=headers)


_thumb_semaphore = asyncio.Semaphore(config.THUMB_MAX_CONCURRENCY)
thumb_inflight: Dict[Path, "asyncio.Future[None]"] = {}


async def ensure_thumb(thumb_path: Path, fn, *args) -> None:
    """限制同時生成數，並讓同一縮圖的並發請求共用同一個工作。"""
    if thumb_path.exists():
        return
    fut = thumb_inflight.get(thumb_path)
    if fut is None:
        async def _job() -> None:
            async with _thumb_semaphore:
                if not thumb_path.exists():
                    await asyncio.get_running_loop().run_in_executor(None, fn, *args)
        fut = asyncio.ensure_future(_job())
        thumb_inflight[thumb_path] = fut
        fut.add_done_callback(lambda _f: thumb_inflight.pop(thumb_path, None))
    await asyncio.shield(fut)


# 預先生成一次只跑一個，保留其餘名額給使用者的即時請求
_prewarm_lock = asyncio.Semaphore(1)
_prewarm_tasks: set = set()


async def _prewarm_thumbs(filename: str) -> None:
    """新照片寫入完成後先產生 WebP 縮圖，避免第一位使用者等待轉檔。"""
    src_path = config.INCOMING_DIR / filename
    async with _prewarm_lock:
        try:
            if not src_path.exists():
                return
            thumb_path = config.THUMB_DIR / f"{filename}.thumb{config.WEBP_EXTENSION}"
            await ensure_photo_thumb(thumb_path, src_path, config.WEBP_FORMAT)
            gallery_cfg = site_settings.load_gallery_config()
            if gallery_cfg.get("enabled", False):
                wm_text = gallery_cfg.get("watermark_text") or config.GALLERY_CONFIG_DEFAULTS["watermark_text"]
                pub_path = pub_thumb_path(filename, config.WEBP_FORMAT)
                await ensure_thumb(
                    pub_path, generate_public_thumbnail, src_path, pub_path, wm_text, config.WEBP_FORMAT,
                )
        except Exception as e:
            logger.warning(f"縮圖預先生成失敗 {filename}: {e}")


def schedule_prewarm(filename: str) -> None:
    task = asyncio.create_task(_prewarm_thumbs(filename))
    _prewarm_tasks.add(task)
    task.add_done_callback(_prewarm_tasks.discard)


def _write_thumb(thumb_path: Path, data: bytes) -> None:
    """先寫暫存檔再替換，避免請求讀到寫到一半的縮圖。"""
    tmp_path = thumb_path.with_name(f"{thumb_path.name}.tmp")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, thumb_path)


def photo_thumb_is_current(thumb_path: Path, src_path: Path) -> bool:
    """縮圖是不是照片目前這個檔案的：產生時把縮圖的修改時間設成和照片相同。照片被換掉又換回來時也分得出來。"""
    try:
        return thumb_path.stat().st_mtime_ns == src_path.stat().st_mtime_ns
    except OSError:
        return False


async def ensure_photo_thumb(thumb_path: Path, src_path: Path, fmt: str) -> None:
    """後台與取件用的縮圖；不是照片目前這個檔案的就重新產生。"""
    if thumb_path.exists() and not photo_thumb_is_current(thumb_path, src_path):
        thumb_path.unlink(missing_ok=True)
    await ensure_thumb(thumb_path, generate_thumbnail, src_path, thumb_path, fmt)


def _write_photo_thumb(src_path: Path, seen: os.stat_result, thumb_path: Path, data: bytes) -> None:
    """照片在產生期間被換掉時不留下縮圖：晚一步寫入會蓋回舊內容，讓別人看到不是自己的照片。"""
    def check() -> None:
        try:
            now = src_path.stat()
        except FileNotFoundError:
            now = None
        if now is None or (now.st_size, now.st_mtime_ns) != (seen.st_size, seen.st_mtime_ns):
            thumb_path.unlink(missing_ok=True)
            raise RuntimeError(f"產生縮圖期間照片被換掉或刪除: {src_path.name}")

    check()
    _write_thumb(thumb_path, data)
    os.utime(thumb_path, ns=(seen.st_mtime_ns, seen.st_mtime_ns))  # 見 photo_thumb_is_current()
    check()


def _open_for_thumb(src_path: Path, mode: str) -> Image.Image:
    img = Image.open(io.BytesIO(src_path.read_bytes()))
    img.draft("RGB", (config.THUMB_SIZE * 2, config.THUMB_SIZE * 2))  # JPEG 縮減解碼，非 JPEG 無作用
    return ImageOps.exif_transpose(img).convert(mode)


def generate_thumbnail(src_path: Path, thumb_path: Path, fmt: str = "WEBP") -> None:
    seen = src_path.stat()
    img = _open_for_thumb(src_path, "RGB")
    img.thumbnail((config.THUMB_SIZE, config.THUMB_SIZE), Image.LANCZOS)
    buf = io.BytesIO()
    if fmt == config.JPEG_FORMAT:
        img.save(buf, config.JPEG_FORMAT, quality=config.THUMB_JPEG_QUALITY, optimize=True)
    else:
        img.save(buf, config.WEBP_FORMAT, quality=72, method=4)
    _write_photo_thumb(src_path, seen, thumb_path, buf.getvalue())


def template_webp_path(template_id: str) -> Path:
    return config.THUMB_DIR / f"{template_id}{config.WEBP_EXTENSION}"


def _generate_template_webp(src_path: Path, webp_path: Path) -> None:
    img = Image.open(io.BytesIO(src_path.read_bytes())).convert("RGBA")
    buf = io.BytesIO()
    img.save(buf, config.WEBP_FORMAT, lossless=True, method=config.WEBP_METHOD)
    webp_path.parent.mkdir(parents=True, exist_ok=True)
    webp_path.write_bytes(buf.getvalue())


async def template_image_response(template_id: str, request: Request) -> Response:
    template_path = template_store.template_path(template_id)
    accept = request.headers.get("accept", "")
    if config.WEBP_MEDIA_TYPE in accept:
        webp_path = template_webp_path(template_id)
        try:
            await ensure_thumb(webp_path, _generate_template_webp, template_path, webp_path)
        except Exception as e:
            logger.error(f"模板 WebP 預覽生成失敗 {template_id}: {e}")
            raise HTTPException(status_code=500, detail="模板預覽生成失敗")
        return cached_file_response(webp_path, request, config.WEBP_MEDIA_TYPE, config.TEMPLATE_CACHE_CONTROL)
    return cached_file_response(template_path, request, config.PNG_MEDIA_TYPE, config.TEMPLATE_CACHE_CONTROL)


@functools.lru_cache(maxsize=1)
def _wm_font_paths() -> tuple:
    paths = [p for p in config.WM_FONT_CANDIDATES[:-3] if os.path.exists(p)]
    if sys.platform != "win32":
        try:
            out = subprocess.run(
                ["fc-match", "-f", "%{file}", ":lang=zh-tw"],
                capture_output=True, text=True, timeout=3,
            ).stdout.strip()
            if out and os.path.exists(out) and out not in paths:
                paths.append(out)
        except Exception:
            pass
    paths += [p for p in config.WM_FONT_CANDIDATES[-3:] if os.path.exists(p)]
    return tuple(paths)


@functools.lru_cache(maxsize=32)
def _wm_font(size: int) -> ImageFont.ImageFont:
    for path in _wm_font_paths():
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    logging.getLogger(__name__).warning("找不到可用的 CJK 字型，浮水印中文可能顯示為方塊；請安裝 fonts-noto-cjk")
    return ImageFont.load_default(size=size)


def pub_thumb_path(filename: str, fmt: str = config.WEBP_FORMAT) -> Path:
    """以 MD5 hash 產生公開縮圖快取路徑，避免中文/特殊字元問題。"""
    key = hashlib.md5(filename.encode("utf-8")).hexdigest()
    extension = config.WEBP_EXTENSION if fmt == config.WEBP_FORMAT else config.JPEG_EXTENSION
    return config.THUMB_DIR / f"pub_{key}{extension}"


def delete_photo_thumbs(filename: str) -> None:
    """刪除一張照片的所有縮圖：後台／取件用與公開（含浮水印），WebP 與 JPEG 都要清。"""
    for extension in (config.WEBP_EXTENSION, config.JPEG_EXTENSION):
        (config.THUMB_DIR / f"{filename}.thumb{extension}").unlink(missing_ok=True)
    for fmt in (config.WEBP_FORMAT, config.JPEG_FORMAT):
        pub_thumb_path(filename, fmt).unlink(missing_ok=True)


def remove_orphans() -> int:
    """清掉原圖或模板已經不在的縮圖（例如直接在資料夾刪除照片），回傳刪除的數量。"""
    # 先列縮圖再列照片：列完縮圖之後才出現的照片不會被誤刪
    thumbs = [path for path in config.THUMB_DIR.iterdir() if path.name != config.WM_FONT_MARKER_NAME]
    keep = {template_webp_path(template_id).name for template_id in template_store.load_templates()}
    for photo in config.INCOMING_DIR.iterdir():
        for fmt, extension in (
            (config.WEBP_FORMAT, config.WEBP_EXTENSION), (config.JPEG_FORMAT, config.JPEG_EXTENSION),
        ):
            keep.add(f"{photo.name}.thumb{extension}")
            keep.add(pub_thumb_path(photo.name, fmt).name)
    unfinished_before = time.time() - config.THUMB_UNFINISHED_MAX_AGE_SECONDS
    removed = 0
    for path in thumbs:
        try:
            if path.name in keep or not path.is_file():
                continue
            if path.suffix == ".tmp" and path.stat().st_mtime > unfinished_before:
                continue  # 正在寫入
            path.unlink()
            removed += 1
        except OSError:
            continue  # 使用中或已被刪除，下次再清
    return removed


def generate_public_thumbnail(
    src_path: Path,
    thumb_path: Path,
    watermark_text: str = "",
    fmt: str = config.WEBP_FORMAT,
) -> None:
    """縮圖 + 浮水印，供公開相簿使用（與管理端縮圖分開快取）。"""
    seen = src_path.stat()
    img = _open_for_thumb(src_path, "RGBA")
    img.thumbnail((config.THUMB_SIZE, config.THUMB_SIZE), Image.LANCZOS)
    w, h = img.size

    font_size = max(13, w // 16)
    font = _wm_font(font_size)
    text = watermark_text or config.GALLERY_CONFIG_DEFAULTS["watermark_text"]

    # Measure text on a dummy surface first
    _tmp_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    bbox = _tmp_draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]

    # Create overlay larger than (w, h) so that after 20° rotation the corners still have coverage
    angle = 20
    pad = int(max(w, h) * math.sin(math.radians(angle))) + font_size
    ow, oh = w + pad * 2, h + pad * 2

    overlay = Image.new("RGBA", (ow, oh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    step_x = tw + max(30, w // 6)
    step_y = th + max(24, h // 8)
    for row, base_y in enumerate(range(-step_y, oh + step_y, step_y)):
        offset_x = (tw // 2) if row % 2 else 0
        for base_x in range(-step_x + offset_x, ow + step_x, step_x):
            draw.text((base_x, base_y), text, font=font, fill=(255, 255, 255, 48))

    rotated = overlay.rotate(angle, expand=False)
    # Crop the center (w, h) region from the rotated overlay
    left = (ow - w) // 2
    top = (oh - h) // 2
    cropped = rotated.crop((left, top, left + w, top + h))

    result = Image.alpha_composite(img, cropped).convert("RGB")
    buf = io.BytesIO()
    if fmt == config.JPEG_FORMAT:
        result.save(buf, config.JPEG_FORMAT, quality=config.THUMB_JPEG_QUALITY, optimize=True)
    else:
        result.save(buf, config.WEBP_FORMAT, quality=72, method=4)
    _write_photo_thumb(src_path, seen, thumb_path, buf.getvalue())
