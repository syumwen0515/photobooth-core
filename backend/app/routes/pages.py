"""公開頁面、登入頁與管理後台頁面。"""

from typing import Optional

from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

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


@router.get("/", response_class=HTMLResponse, tags=["Pages"])
async def get_index(request: Request) -> str:
    try:
        return web.apply_nonce(web.get_html("index.html"), request.state.csp_nonce)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


@router.get(config.SELFIE_PAGE_ROUTE, response_class=HTMLResponse, tags=["Pages"])
async def get_selfie_page(request: Request) -> str:
    html = web.with_public_theme(web.get_html("app.html")).replace(
        config.QR_CODE_GENERATOR_PLACEHOLDER, web.get_html("vendor/qrcode-generator-1.4.4.js")
    )
    return web.apply_nonce(html, request.state.csp_nonce)


@router.get("/login", response_class=HTMLResponse, tags=["Pages"])
async def get_login_page(
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    if auth.validate_session(pb_session):
        return RedirectResponse(url="/admin", status_code=302)
    try:
        return HTMLResponse(web.apply_nonce(web.get_html("login.html"), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


@router.get("/admin", response_class=HTMLResponse, tags=["Pages"])
async def get_admin_page(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Response:
    if not auth.validate_session(pb_session):
        return RedirectResponse(url="/login", status_code=302)
    try:
        return HTMLResponse(web.apply_nonce(web.get_html("admin.html"), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")
