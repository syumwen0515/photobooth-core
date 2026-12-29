"""客人取件：輸入取件碼、下載頁與照片下載。"""

import asyncio
import functools
import json
import logging
from typing import Dict, Mapping, Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse

from app import config, photo_metadata, photo_stats, pickup_access, pickup_codes, request_security, thumbnails, web

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(config.PICKUP_PAGE_ROUTE, response_class=HTMLResponse, tags=["Photo Pickup"])
async def get_pickup_page(request: Request) -> HTMLResponse:
    """網頁取件：輸入取件碼領取照片（LINE Bot 以外的另一個入口）。"""
    try:
        return _pickup_page(request)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


def _pickup_page(
    request: Request, status_code: int = 200, notice: str = "", headers: Optional[Mapping[str, str]] = None,
) -> HTMLResponse:
    """輸入取件碼的頁面；notice 是一開啟就顯示的說明（取件連結無效或暫停查詢時）。"""
    headers = dict(headers or {})
    html = web.with_public_theme(web.get_html("pickup.html"))
    html = html.replace("{notice}", notice).replace("{retry_after}", headers.get("Retry-After", ""))
    return HTMLResponse(web.apply_nonce(html, request.state.csp_nonce), status_code=status_code, headers=headers)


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
    await pickup_codes.check_photo(payload.get("code"))
    try:
        code, _ = pickup_codes.resolve_pickup_code(request, payload.get("code"))
    except pickup_codes.PickupNotFound:
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    return {"download_url": f"/download/{code}"}


@router.get("/download/{code}", tags=["Photo Pickup"])
async def photo_download_page(code: str, request: Request) -> HTMLResponse:
    await pickup_codes.check_photo(code)
    try:
        code, _ = pickup_codes.resolve_pickup_code(request, code)
    except pickup_codes.PickupNotFound:
        # 直接給可以重新輸入的頁面，不必先按連結
        return _pickup_page(request, 404, "not-found")
    except HTTPException as exc:
        if exc.status_code == 503:
            return _pickup_page(request, 503, "unavailable")
        if exc.status_code != 429:
            raise
        return _pickup_page(request, 429, exc.headers[config.RATE_LIMIT_REASON_HEADER], exc.headers)
    try:
        html = web.apply_nonce(web.with_public_theme(web.get_html("download.html")), request.state.csp_nonce).replace(
            "{code}", code
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")
    return HTMLResponse(html)


@router.get("/api/photo/{code}", tags=["Photo Pickup"])
async def serve_photo(code: str, request: Request, dl: int = 0, prefetch: int = 0) -> StreamingResponse:
    """取件原圖：移除 EXIF／GPS／XMP 等中繼資料後提供（影像資料不重新編碼）。

    prefetch=1 是取件頁一開啟就先抓的原圖，不算取件；客人按下載時由頁面呼叫 /picked。

    管理端 /static/incoming/ 仍是相機原檔；這裡是公開取件出口，不得改回直接回傳原檔。
    """
    await pickup_codes.check_photo(code)
    try:
        code, file_path = pickup_codes.resolve_pickup_code(request, code)
    except pickup_codes.PickupNotFound:
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    still_allowed = functools.partial(pickup_access.still_allowed, code, file_path)
    try:
        cleaned = await asyncio.get_running_loop().run_in_executor(
            None, photo_metadata.plan_clean_photo, file_path
        )
    except Exception as e:
        logger.error(f"取件照片中繼資料移除失敗 {file_path.name}: {e}")
        raise HTTPException(status_code=422, detail="照片檔案已損壞，請洽現場人員")
    filename = file_path.name
    if not still_allowed():  # 查到之後、讀完之前檔案被換掉，或取件碼已經停用
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    if not prefetch:
        photo_stats.record_pickup(filename)
    ext = file_path.suffix.lower()
    media_type = {"png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(ext.lstrip("."), "image/jpeg")
    disposition = f"attachment; filename*=UTF-8''{quote(filename)}" if dl else "inline"
    return StreamingResponse(
        # 同步產生器由 Starlette 放到 threadpool 讀檔；傳送途中檔案被換掉或取件碼停用時中斷下載
        cleaned.iter_bytes(still_allowed),
        media_type=media_type,
        headers={"Content-Disposition": disposition, "Content-Length": str(cleaned.size)},
    )


@router.post("/api/photo/{code}/picked", status_code=204, tags=["Photo Pickup"])
async def mark_photo_picked(code: str, request: Request) -> Response:
    """客人按下載後計入取件統計；每張照片只算第一次。"""
    if not request_security.origin_allowed(request):
        raise HTTPException(status_code=403, detail="不允許的來源")
    await pickup_codes.check_photo(code)
    try:
        _, file_path = pickup_codes.resolve_pickup_code(request, code)
    except pickup_codes.PickupNotFound:
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    photo_stats.record_pickup(file_path.name)
    return Response(status_code=204)


@router.get("/api/photo/{code}/thumb", tags=["Photo Pickup"])
async def serve_photo_thumb(code: str, request: Request) -> Response:
    """取件預覽縮圖（480px，無浮水印）：依 Accept header 回傳 WebP 或 JPEG，相容 iOS 13 等不支援 WebP 的瀏覽器。"""
    await pickup_codes.check_photo(code)
    try:
        code, src_path = pickup_codes.resolve_pickup_code(request, code)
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

    content = None
    try:
        await thumbnails.ensure_photo_thumb(thumb_path, src_path, fmt)
        content = await asyncio.get_running_loop().run_in_executor(None, thumb_path.read_bytes)
    except Exception as e:
        logger.error(f"取件縮圖生成失敗 {filename}: {e}")
    # 讀完之後、送出之前再確認：檔案沒有被換掉、取件碼仍然有效，而且縮圖是這個檔案的
    if not pickup_access.still_allowed(code, src_path):
        thumbnails.delete_photo_thumbs(filename)
        raise HTTPException(status_code=404, detail=config.PICKUP_NOT_FOUND_DETAIL)
    if content is None:
        raise HTTPException(status_code=500, detail="縮圖生成失敗")
    # 送出的是已經讀進記憶體的內容；快取標頭由 private_no_store 統一加上，不讓瀏覽器在停用後仍看得到
    return Response(content, media_type=media_type, headers={"Vary": "Accept"})
