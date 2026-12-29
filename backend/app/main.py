"""應用程式組裝：建立 FastAPI app，依序掛上 middleware、靜態目錄與各功能的路由。

功能實作不放在這裡：路由在 app/routes/，共用邏輯在 app/ 各模組。
"""
import logging
import sys

from fastapi import FastAPI

from app.environment import ConfigurationError

try:
    from app import config
except ConfigurationError as exc:
    sys.exit(f"\n{exc}\n")  # 只顯示填錯的項目，不顯示程式錯誤訊息

from app import auth_errors, lifecycle, middleware, route_security
from app.routes import (
    accounts, backups, cloudflare, gallery, incoming, line, live, logs, mfa, ngrok, pages, pickup, pickup_admin, reset,
    selfie, settings, site, stats, system, templates, tunnel,
)
from app.web import CachedStaticFiles

logger = logging.getLogger(__name__)

ROUTE_MODULES = (
    pages, live, system, accounts, mfa, site, backups, gallery, incoming, tunnel, ngrok, cloudflare, line, pickup, pickup_admin,
    templates, selfie, settings, stats, logs, reset,
)


def create_app() -> FastAPI:
    app = FastAPI(
        title=config.APP_TITLE,
        version=config.APP_VERSION,
        description=config.APP_DESCRIPTION,
        # 不提供 API 文件頁：頁面需要外部腳本，會被安全標頭擋下；API 清單在 docs/api.md
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifecycle.lifespan,
    )
    auth_errors.install(app)
    middleware.install(app)
    _mount_static(app)
    for module in ROUTE_MODULES:
        # 直接併入而不用 include_router()：掃描偵測、操作紀錄與掃描清單防呆會逐一走訪 app.router.routes，
        # 新版 FastAPI 的 include_router() 只放一個巢狀物件，看不到個別路由
        app.router.routes.extend(module.router.routes)
    for problem in route_security.problems(app.router.routes):
        logger.error("✗ 路由安全分類有誤，這個功能會被拒絕：%s", problem)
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
