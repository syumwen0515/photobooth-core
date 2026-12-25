"""應用程式組裝：建立 FastAPI app，依序掛上 middleware、靜態目錄與各功能的路由。

功能實作不放在這裡：路由在 app/routes/，共用邏輯在 app/ 各模組。
"""
from fastapi import FastAPI

from app import config, lifecycle, middleware
from app.routes import (
    accounts, backups, cloudflare, gallery, incoming, line, live, logs, ngrok, pages, pickup, reset,
    selfie, settings, site, stats, system, templates, tunnel,
)
from app.web import CachedStaticFiles

ROUTE_MODULES = (
    pages, live, system, accounts, site, backups, gallery, incoming, tunnel, ngrok, cloudflare, line, pickup,
    templates, selfie, settings, stats, logs, reset,
)


def create_app() -> FastAPI:
    app = FastAPI(
        title=config.APP_TITLE,
        version=config.APP_VERSION,
        description=config.APP_DESCRIPTION,
        docs_url="/api/docs" if config.ENABLE_API_DOCS else None,
        redoc_url="/api/redoc" if config.ENABLE_API_DOCS else None,
        openapi_url="/api/openapi.json" if config.ENABLE_API_DOCS else None,
        lifespan=lifecycle.lifespan,
    )
    middleware.install(app)
    _mount_static(app)
    for module in ROUTE_MODULES:
        # 直接併入而不用 include_router()：掃描偵測、操作紀錄與掃描清單防呆會逐一走訪 app.router.routes，
        # 新版 FastAPI 的 include_router() 只放一個巢狀物件，看不到個別路由
        app.router.routes.extend(module.router.routes)
    return app


def _mount_static(app: FastAPI) -> None:
    # 原始照片只給已登入的管理員：只能存在該瀏覽器的私人快取，每次使用前以 ETag 確認（未變更回 304）
    app.mount(
        config.STATIC_INCOMING_ROUTE,
        CachedStaticFiles(directory=str(config.INCOMING_DIR), cache_control=config.INCOMING_CACHE_CONTROL),
        name="incoming_photos",
    )
    app.mount(
        config.STATIC_BG_ROUTE,
        CachedStaticFiles(directory=str(config.BG_DIR), cache_control=config.BG_CACHE_CONTROL),
        name="bg",
    )
    app.mount(config.STATIC_FONTS_ROUTE, CachedStaticFiles(directory=str(config.FONTS_DIR)), name="fonts")


app = create_app()
