"""HTTP middleware；執行順序由 install() 決定，不可任意調換。"""

import hmac
import logging
import secrets
import time
from typing import Any, Dict, Tuple

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Match

from app import (
    app_state, auth, auth_errors, config, pickup_access, rate_limits, request_security, route_security, scan_guard, site_settings,
    storage_jobs, storage_space,
)
from app.request_limits import RequestBodyLimitMiddleware

logger = logging.getLogger(__name__)


class RuntimeCORSMiddleware(CORSMiddleware):
    """允許的跨來源以後台系統參數為準，儲存後立即生效（環境變數 CORS_ORIGINS 仍優先）。"""

    def is_allowed_origin(self, origin: str) -> bool:
        return origin.lower() in app_state.setting("cors_origins")


def _backup_guard_applies(request: Request) -> bool:
    path = request.url.path
    return (
        request.method in ("POST", "PUT", "PATCH", "DELETE")
        and path.startswith(config.API_ADMIN_PREFIX + "/")
        and not any(path.startswith(prefix) for prefix in config.BACKUP_GUARD_EXEMPT_PREFIXES)
    )


async def backup_running_guard(request: Request, call_next):
    """備份建立中時，會改動 storage 的管理操作先回 409 警告；管理員確認後才執行。

    備份等操作真的執行了才停止：權限、密碼或內容有誤而被拒絕（4xx）時，資料沒有變動，備份繼續。
    """
    if storage_jobs.backup_stop_confirmed(request):
        # 確認的是現在這一份；等待驗證期間換成另一份就不算確認過（見 storage_jobs）
        request.state.confirmed_backup = app_state.backup_jobs.running()
    job = app_state.backup_jobs.running() if _backup_guard_applies(request) else None
    username = job and auth.validate_session(request.cookies.get(config.SESSION_COOKIE_NAME), touch=False)
    if not username:  # 未登入的請求交給路由回 401，不透露也不能取消備份
        return await call_next(request)
    if username != config.SUPER_ADMIN_USERNAME:  # 只有 admin 能停止備份
        return JSONResponse({"detail": "管理員正在建立備份，請等備份完成後再操作"}, status_code=409)
    if not storage_jobs.backup_stop_confirmed(request):
        return JSONResponse({"detail": "備份正在建立中，執行此操作會停止備份", "backup_running": True}, status_code=409)
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        if not 400 <= status < 500 and app_state.backup_jobs.discard_changed(job):
            logger.warning("⚠ %s 執行了 %s %s，已停止建立中的備份", username, request.method, request.url.path)


async def restore_maintenance_gate(request: Request, call_next):
    """還原備份期間擋下其他請求，並記錄進行中的請求數供還原前等待。"""
    path = request.url.path
    if path in (config.API_ADMIN_RESTORE_STATUS_ROUTE, config.HEALTH_LIVE_ROUTE):
        return await call_next(request)
    if app_state.maintenance_active:
        if request.method == "GET" and not path.startswith("/api/"):
            return HTMLResponse(
                config.MAINTENANCE_PAGE_HTML,
                status_code=503,
                headers={"Retry-After": str(config.BACKUP_RESTORE_RETRY_AFTER_SECONDS)},
            )
        return JSONResponse(
            {"detail": "系統正在還原備份，請稍後再試", "maintenance": True},
            status_code=503,
            headers={"Retry-After": str(config.BACKUP_RESTORE_RETRY_AFTER_SECONDS)},
        )
    app_state.inflight_requests += 1
    try:
        return await call_next(request)
    finally:
        app_state.inflight_requests -= 1


async def protect_admin_requests(request: Request, call_next):
    path = request.url.path
    if request_security.is_admin_path(path):
        if not request_security.admin_ip_allowed(request):
            return JSONResponse({"detail": "管理端來源不允許"}, status_code=403)
        if not request_security.origin_allowed(request):
            return JSONResponse({"detail": "不允許的來源"}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            expected = request_security.csrf_token(request)
            supplied = request.headers.get(config.CSRF_HEADER_NAME, "")
            if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
                return JSONResponse({"detail": "CSRF 驗證失敗"}, status_code=403)
    return await call_next(request)


_COMPOSITE_ROUTE = f"{config.API_CUSTOMER_PREFIX}/composite"


async def gate_customer_composite(request: Request, call_next):
    """自拍合成的開放、速率與磁碟空間檢查必須在讀取上傳內容之前完成。

    FastAPI 會先把整個 multipart（最多約 145 MB）收進暫存檔才執行路由函式，
    放在路由裡檢查時，關閉自拍或超過速率限制的請求仍會先佔用頻寬與磁碟。
    """
    if request.method == "POST" and request.url.path == _COMPOSITE_ROUTE:
        if not site_settings.load_selfie_config()["enabled"]:
            return JSONResponse({"detail": "自拍活動尚未開放"}, status_code=403)
        if not rate_limits.check_selfie_rate_limit(request_security.get_client_ip(request)):
            return JSONResponse({"detail": "請求過於頻繁，請稍後再試"}, status_code=429)
        if not pickup_access.intake_open():  # 合成之後也領不到，先請客人找工作人員；相機與後台上傳不受影響
            return JSONResponse({"detail": config.PICKUP_UNAVAILABLE_DETAIL, "pickup": True}, status_code=503)
        storage = storage_space.status()
        if storage["blocked"]:
            logger.warning("儲存空間不足，暫停受理自拍合成（剩餘 %s bytes）", storage["free_bytes"])
            return JSONResponse({"detail": "系統儲存空間不足，請通知現場人員", "storage": True}, status_code=503)
    return await call_next(request)


async def protect_static_incoming(request: Request, call_next):
    """封鎖未授權的原始照片直接存取（繞過取件碼機制的後門）。
    公開縮圖（含浮水印）走 /api/gallery/thumb/；原始檔必須通過 /api/photo/{code} 或管理員 session。
    此 middleware 後定義，執行順序優先於 add_security_headers。
    """
    if request.url.path.startswith(config.STATIC_INCOMING_ROUTE + "/"):
        pb_session = request.cookies.get(config.SESSION_COOKIE_NAME)
        if not auth.validate_session(pb_session):
            return Response(
                status_code=401,
                content="需要管理員登入才能直接存取原始照片。請透過取件碼頁面 /download/{code} 取件。",
                media_type="text/plain; charset=utf-8",
                headers={"X-Content-Type-Options": "nosniff"},
            )
    return await call_next(request)


async def detect_scan_probes(request: Request, call_next):
    request_security.warn_if_forwarded_ip_ignored(request)
    ip = rate_limits.rate_limit_key(request_security.get_client_ip(request))
    now = time.monotonic()
    # 已登入的管理員常和客人共用同一個 Wi-Fi IP：不計數，也不受別人觸發的封鎖影響
    signed_in = bool(auth.signed_in_user(request.cookies.get(config.SESSION_COOKIE_NAME)))
    if not signed_in and scan_guard.scan_is_blocked(ip, now):
        return scan_guard.scan_block_response(request, ip, now)

    path = scan_guard.normalize_scan_path(request.url.path)
    if scan_guard.is_sensitive_scan_path(path) or scan_guard.is_nested_sensitive_scan_path(path, request):
        if not signed_in and scan_guard.record_scan_probe(ip, path, now):
            return scan_guard.scan_block_response(request, ip, now)
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    # Mounted applications may update root_path in the shared scope.
    original_scope = request.scope.copy()
    response = await call_next(request)
    if response.status_code == 404 and not signed_in and not scan_guard.is_ignored_missing_path(path):
        if all(route.matches(original_scope)[0] == Match.NONE for route in request.app.router.routes):
            now = time.monotonic()
            if scan_guard.record_not_found(ip, path, now):
                return scan_guard.scan_block_response(request, ip, now)
    return response


async def refuse_when_accounts_unavailable(request: Request, call_next):
    """其他 middleware 檢查登入時遇到帳號資料讀不到：回 503，不當成已登入，也不變成 500。"""
    try:
        return await call_next(request)
    except auth_errors.HANDLED as exc:
        return auth_errors.response_for(exc)


async def add_security_headers(request: Request, call_next):
    nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = nonce
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Robots-Tag"] = config.X_ROBOTS_TAG
    # 只有客戶自拍頁需要相機權限；其餘路徑維持全面禁用
    camera_policy = "camera=(self)" if request.url.path == config.SELFIE_PAGE_ROUTE else "camera=()"
    response.headers["Permissions-Policy"] = f"{camera_policy}, microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        f"style-src 'self' 'nonce-{nonce}' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self'"
    )
    if config.SECURE_COOKIES:
        response.headers["Strict-Transport-Security"] = config.HSTS_HEADER
    return response


def _under_prefix(path: str, prefixes: Tuple[str, ...]) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


async def private_no_store(request: Request, call_next):
    """後台（個資與一次性 nonce）與取件（客人照片與取件碼）：沒有自訂快取規則的回應一律 no-store。

    在這裡統一加上，404、422、429 與維護中的 503 才不會漏掉。
    """
    response = await call_next(request)
    if "cache-control" in response.headers:
        return response
    path = request.url.path
    if path in config.ADMIN_PAGE_ROUTES or _under_prefix(path, config.PRIVATE_NO_STORE_PREFIXES):
        response.headers["Cache-Control"] = "no-store"
    elif _under_prefix(path, config.PICKUP_NO_STORE_PREFIXES):
        response.headers.update(config.PICKUP_NO_STORE_HEADERS)
    elif response.status_code == 422:
        response.headers["Cache-Control"] = "no-store"  # 說明的是使用者剛送出的內容
    return response


def _audit_route_path(request: Request) -> Tuple[str, Dict[str, Any]]:
    """請求對應的路由樣板與路徑參數；被 middleware 擋下、還沒進路由時自行比對。"""
    route = request.scope.get("route")
    if getattr(route, "path", None):
        return route.path, dict(request.scope.get("path_params") or {})
    scope = {**request.scope}
    for candidate in request.app.router.routes:
        match, child = candidate.matches(scope)
        if match == Match.FULL and getattr(candidate, "path", None):
            return candidate.path, dict(child.get("path_params") or {})
    return request.url.path, {}


def _audit_should_record(method: str, route_path: str, status: int, has_actor: bool) -> bool:
    if (method, route_path) in config.AUDIT_SKIP_ROUTES or status in config.AUDIT_SKIP_STATUS:
        return False
    if method == "GET" and route_path not in config.AUDIT_GET_ROUTES:
        return False  # 一般檢視不記錄，只記下載備份、金鑰與日誌
    if route_path in config.AUDIT_LOGIN_ROUTES and method == "POST":
        return status < 400 or status in (401, 403, 429)  # 登入成功、密碼錯誤、被暫停
    if not has_actor:
        return False  # 未登入的請求交給系統日誌與掃描偵測，不灌進操作紀錄
    return status < 400 or status in (401, 403) or status >= 500


# 未登入者被擋下（429／403）的登入嘗試：同一來源每分鐘只記第一筆，避免灌滿操作紀錄把真正的紀錄擠掉。
# 密碼錯誤（401）本身受登入速率限制約束，逐筆記錄。
_audit_blocked_logins: Dict[str, float] = {}


def _audit_login_repeat(ip: str, status: int) -> bool:
    if status not in (403, 429):
        return False
    now = time.monotonic()
    key = f"{rate_limits.rate_limit_key(ip)}|{status}"
    for stale in [k for k, at in _audit_blocked_logins.items() if now - at >= config.AUDIT_BLOCKED_LOGIN_INTERVAL_SECONDS]:
        del _audit_blocked_logins[stale]
    if key in _audit_blocked_logins:
        return True
    _audit_blocked_logins[key] = now
    return False


async def audit_admin_actions(request: Request, call_next):
    """把後台會改變狀態的操作（與下載備份、日誌等）寫進操作紀錄。

    放在 CSRF、IP 白名單、備份保護、維護模式等 middleware 外層，已登入者被這些檢查擋下也會留下紀錄。
    不記錄 request body（可能含密碼），只記路由、路徑參數與路由以 audit_note() 補充的說明。
    """
    path = request.url.path
    method = request.method
    if not path.startswith(config.AUDIT_PATH_PREFIXES) or method in ("HEAD", "OPTIONS"):
        return await call_next(request)
    # 先記下操作者：登出、改密碼、還原後 Session 會失效
    actor = auth.signed_in_user(request.cookies.get(config.SESSION_COOKIE_NAME)) or ""
    has_session = bool(actor)
    note: Dict[str, Any] = {}
    token = app_state.audit_ctx.set(note)
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        app_state.audit_ctx.reset(token)
        route_path, path_params = _audit_route_path(request)
        actor = note.get("actor") or actor
        ip = request_security.get_client_ip(request)
        if (
            (note.get("executed") or _audit_should_record(method, route_path, status, bool(actor)))
            and (has_session or not _audit_login_repeat(ip, status))
        ):
            detail = {key: str(value) for key, value in path_params.items()}
            detail.update(note.get("detail") or {})
            app_state.audit_log.record(
                actor=actor or "(未登入)", ip=ip, method=method, path=path,
                route=route_path,
                action=config.AUDIT_ACTION_LABELS.get((method, route_path), (f"{method} {route_path}",))[0],
                status=status, detail=detail,
            )
            if app_state.audit_log.error:
                logger.warning("⚠ %s", app_state.audit_log.error)


def install(app: FastAPI) -> None:
    """依序掛上所有 middleware。後加的在外層、先執行；安全檢查彼此依賴這個順序。"""
    # 最內層：前面的來源、CSRF、維護模式等檢查都通過後，才看路由的安全分類
    app.add_middleware(route_security.RouteSecurityMiddleware)
    app.add_middleware(
        RequestBodyLimitMiddleware,
        default_limit=config.DEFAULT_REQUEST_BODY_LIMIT_BYTES,
        route_limits={
            ("POST", f"{config.API_ADMIN_PREFIX}/upload-bg"): config.MAX_STANDARD_UPLOAD_REQUEST_BYTES,
            ("POST", config.ADMIN_FAVICON_ROUTE): config.MAX_FAVICON_REQUEST_BYTES,
            ("POST", f"{config.API_ADMIN_PREFIX}/upload-incoming"): config.MAX_STANDARD_UPLOAD_REQUEST_BYTES,
            ("POST", f"{config.API_ADMIN_PREFIX}/fonts"): config.MAX_FONT_BATCH_REQUEST_BYTES,
            ("POST", f"{config.API_ADMIN_PREFIX}/templates"): config.MAX_TEMPLATE_REQUEST_BYTES,
            ("POST", f"{config.API_ADMIN_PREFIX}/templates/replace-image"): config.MAX_TEMPLATE_REQUEST_BYTES,
            ("POST", _COMPOSITE_ROUTE): config.MAX_COMPOSITE_REQUEST_BYTES,
            ("POST", config.API_ADMIN_RESTORE_UPLOAD_ROUTE): config.BACKUP_RESTORE_MAX_UPLOAD_BYTES,
        },
    )
    app.add_middleware(
        RuntimeCORSMiddleware,
        allow_origins=config.CORS_ORIGINS,
        allow_credentials=config.CORS_ALLOW_CREDENTIALS,
        allow_methods=config.CORS_ALLOW_METHODS,
        allow_headers=config.CORS_ALLOW_HEADERS,
    )
    for dispatch in (
        backup_running_guard,
        restore_maintenance_gate,
        protect_admin_requests,
        gate_customer_composite,
        protect_static_incoming,
        detect_scan_probes,
        refuse_when_accounts_unavailable,
        add_security_headers,
        private_no_store,
        audit_admin_actions,
    ):
        app.middleware("http")(dispatch)
    # 最外層：壓縮 HTML / JSON 等文字回應（admin.html 約 260 KB）；圖片、備份等已壓縮內容略過
    app.add_middleware(
        GZipMiddleware,
        minimum_size=config.GZIP_MINIMUM_SIZE,
        exclude_content_types=config.GZIP_EXCLUDED_CONTENT_TYPES,
    )
