"""公開頁面、登入頁與管理後台頁面。"""

import asyncio
import functools
import io
from typing import Optional

from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from PIL import Image, ImageOps

from app import auth, config, thumbnails, web

router = APIRouter()


@router.get(config.ROBOTS_TXT_ROUTE, response_class=PlainTextResponse, include_in_schema=False)
async def get_robots_txt() -> PlainTextResponse:
    """告訴守規矩的爬蟲整站都不要抓；不守規矩的交給掃描偵測或 ngrok 擋爬蟲範本。"""
    return PlainTextResponse(config.ROBOTS_TXT_BODY, headers={"Cache-Control": "public, max-age=86400"})


@router.get(config.FAVICON_ROUTE, response_class=Response, status_code=204, include_in_schema=False)
async def get_favicon(request: Request) -> Response:
    if not config.FAVICON_FILE.is_file():
        return Response(status_code=204, headers={"Cache-Control": "no-cache"})
    try:
        return thumbnails.cached_file_response(config.FAVICON_FILE, request, config.FAVICON_MEDIA_TYPE, "no-cache", vary=None)
    except FileNotFoundError:
        return Response(status_code=204, headers={"Cache-Control": "no-cache"})


@functools.lru_cache(maxsize=1)
def _apple_touch_icon(version: str) -> bytes:
    """由目前的網站圖示產生；version 是檔案版本，換圖示後才重新產生。"""
    with Image.open(io.BytesIO(config.FAVICON_FILE.read_bytes()), formats=("ICO",)) as source:
        icon = source.convert("RGBA")  # 開啟 ICO 時預設就是最大的尺寸
    size = (config.APPLE_TOUCH_ICON_SIZE, config.APPLE_TOUCH_ICON_SIZE)
    icon = ImageOps.pad(icon, size, Image.LANCZOS, color=(0, 0, 0, 0))
    canvas = Image.new("RGB", size, config.APPLE_TOUCH_ICON_BACKGROUND)
    canvas.paste(icon, mask=icon.getchannel("A"))
    buffer = io.BytesIO()
    canvas.save(buffer, "PNG")
    return buffer.getvalue()


@router.get(config.APPLE_TOUCH_ICON_ROUTES[0], response_class=Response, include_in_schema=False)
@router.get(config.APPLE_TOUCH_ICON_ROUTES[1], response_class=Response, include_in_schema=False)
async def get_apple_touch_icon(variant: str = "") -> Response:
    """iPhone 加入主畫面或書籤時會自動索取的圖示；尚未設定網站圖示時與 /favicon.ico 一樣回 204。"""
    version = web.file_version(config.FAVICON_FILE)
    if version is None:
        return Response(status_code=204, headers={"Cache-Control": "no-cache"})
    try:
        content = await asyncio.get_running_loop().run_in_executor(None, _apple_touch_icon, version)
    except (OSError, SyntaxError, ValueError):
        return Response(status_code=204, headers={"Cache-Control": "no-cache"})
    return Response(content, media_type=config.PNG_MEDIA_TYPE, headers={"Cache-Control": "no-cache"})


@router.get("/", response_class=HTMLResponse, tags=["Pages"])
async def get_index(request: Request) -> str:
    try:
        return web.apply_nonce(web.get_html("index.html"), request.state.csp_nonce)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


def _with_qr_library(html: str) -> str:
    return html.replace(config.QR_CODE_GENERATOR_PLACEHOLDER, web.get_html("vendor/qrcode-generator-1.4.4.js"))


@router.get(config.SELFIE_PAGE_ROUTE, response_class=HTMLResponse, tags=["Pages"])
async def get_selfie_page(request: Request) -> str:
    html = _with_qr_library(web.with_public_theme(web.get_html("app.html")))
    return web.apply_nonce(html, request.state.csp_nonce)


@router.get("/login", response_class=HTMLResponse, tags=["Pages"])
async def get_login_page(
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    if auth.signed_in_user(pb_session):  # 帳號資料讀不到時仍顯示登入頁，送出後會說明原因
        return RedirectResponse(url="/admin", status_code=302)
    try:
        return HTMLResponse(web.apply_nonce(_with_qr_library(web.with_public_theme(web.get_html("login.html"))), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


@router.get("/admin", response_class=HTMLResponse, tags=["Pages"])
async def get_admin_page(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Response:
    if not auth.validate_session(pb_session):
        # 帶著舊的登入 Cookie：曾經登入過，登入頁要說明為什麼得重新登入。網址的 # 由瀏覽器保留
        return RedirectResponse(url="/login?reason=expired" if pb_session else "/login", status_code=302)
    try:
        return HTMLResponse(web.apply_nonce(_with_qr_library(web.get_html("admin.html")), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")
