"""客人取件：輸入取件碼、下載頁與照片下載。"""

import asyncio
import json
import logging
from typing import Dict
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse

from app import config, photo_metadata, photo_stats, pickup_codes, request_security, thumbnails, web

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(config.PICKUP_PAGE_ROUTE, response_class=HTMLResponse, tags=["Photo Pickup"])
async def get_pickup_page(request: Request) -> HTMLResponse:
    """網頁取件：輸入取件碼領取照片（LINE Bot 以外的另一個入口）。"""
    try:
        return HTMLResponse(web.apply_nonce(web.with_public_theme(web.get_html("pickup.html")), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


@router.post(config.API_PICKUP_ROUTE, tags=["Photo Pickup"])
async def lookup_pickup_code(request: Request) -> Dict[str, str]:
    """查詢取件碼，成功回傳取件頁網址。

    - 只接受 JSON（跨站表單無法不經 CORS 預檢送出 JSON，避免他站代替訪客亂猜、害訪客被暫停）
    - 有帶 Origin 時必須是本站
    - 格式不符（含非字串、過長）與查無照片回應完全相同（同狀態碼、同訊息），也都計入錯誤次數
    - body 大小由 RequestBodyLimitMiddleware 的預設上限限制
    """
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="僅接受 JSON")
    if not request_security.origin_allowed(request):
        raise HTTPException(status_code=403, detail="不允許的來源")
    try:
        payload = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="格式錯誤")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="格式錯誤")
    try:
        code, _ = pickup_codes.resolve_pickup_code(request, payload.get("code"))
    except pickup_codes.PickupNotFound:
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    return {"download_url": f"/download/{code}"}


@router.get("/download/{code}", tags=["Photo Pickup"])
async def photo_download_page(code: str, request: Request) -> HTMLResponse:
    try:
        code, _ = pickup_codes.resolve_pickup_code(request, code)
    except pickup_codes.PickupNotFound:
        return HTMLResponse(
            "<!DOCTYPE html><html lang='zh-TW'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<meta name='robots' content='noindex, nofollow, noarchive, noimageindex'>"
            "<title>找不到照片</title></head><body>"
            "<h3>找不到照片，取件碼可能已過期或不存在。</h3>"
            f"<p><a href='{config.PICKUP_PAGE_ROUTE}'>重新輸入取件碼</a></p></body></html>",
            status_code=404,
        )
    try:
        html = web.apply_nonce(web.with_public_theme(web.get_html("download.html")), request.state.csp_nonce).replace(
            "{code}", code
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")
    return HTMLResponse(html)


@router.get("/api/photo/{code}", tags=["Photo Pickup"])
async def serve_photo(code: str, request: Request, dl: int = 0) -> StreamingResponse:
    """取件原圖：移除 EXIF／GPS／XMP 等中繼資料後提供（影像資料不重新編碼）。

    管理端 /static/incoming/ 仍是相機原檔；這裡是公開取件出口，不得改回直接回傳原檔。
    """
    try:
        _, file_path = pickup_codes.resolve_pickup_code(request, code)
    except pickup_codes.PickupNotFound:
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    try:
        cleaned = await asyncio.get_running_loop().run_in_executor(
            None, photo_metadata.plan_clean_photo, file_path
        )
    except Exception as e:
        logger.error(f"取件照片中繼資料移除失敗 {file_path.name}: {e}")
        raise HTTPException(status_code=422, detail="照片檔案已損壞，請洽現場人員")
    filename = file_path.name
    photo_stats.record_pickup(filename)
    ext = file_path.suffix.lower()
    media_type = {"png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(ext.lstrip("."), "image/jpeg")
    disposition = f"attachment; filename*=UTF-8''{quote(filename)}" if dl else "inline"
    return StreamingResponse(
        cleaned.iter_bytes(),  # 同步產生器由 Starlette 放到 threadpool 讀檔
        media_type=media_type,
        headers={"Content-Disposition": disposition, "Content-Length": str(cleaned.size)},
    )


@router.get("/api/photo/{code}/thumb", tags=["Photo Pickup"])
async def serve_photo_thumb(code: str, request: Request) -> Response:
    """取件預覽縮圖（480px，無浮水印）：依 Accept header 回傳 WebP 或 JPEG，相容 iOS 13 等不支援 WebP 的瀏覽器。"""
    try:
        _, src_path = pickup_codes.resolve_pickup_code(request, code)
    except pickup_codes.PickupNotFound:
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    filename = src_path.name

    accept = request.headers.get("accept", "")
    if "image/webp" in accept:
        thumb_path = config.THUMB_DIR / f"{filename}.thumb.webp"
        media_type = "image/webp"
        fmt = "WEBP"
    else:
        thumb_path = config.THUMB_DIR / f"{filename}.thumb.jpg"
        media_type = "image/jpeg"
        fmt = "JPEG"

    if not thumb_path.exists():
        try:
            await thumbnails.ensure_thumb(thumb_path, thumbnails.generate_thumbnail, src_path, thumb_path, fmt)
        except Exception as e:
            logger.error(f"取件縮圖生成失敗 {filename}: {e}")
            raise HTTPException(status_code=500, detail="縮圖生成失敗")
    return thumbnails.cached_file_response(thumb_path, request, media_type, config.THUMB_CACHE_CONTROL)
