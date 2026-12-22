import asyncio
import contextvars
import csv
import functools
import hashlib
import hmac
import io
import ipaddress
import json
import os
import posixpath
import re
import subprocess
import sys
import secrets
import logging
import math
import shutil
import threading
import time
import tempfile
from collections import defaultdict, deque
from urllib.parse import quote, unquote, urlsplit
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Literal, Optional, Tuple

import bleach
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, WebSocket, WebSocketDisconnect, Cookie, Query, Request
from websockets.exceptions import ConnectionClosedError
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse, Response, JSONResponse, PlainTextResponse, StreamingResponse
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Match, Mount
from PIL import Image, ImageOps, ImageDraw, ImageFont
from markdown_it import MarkdownIt
from pydantic import BaseModel, Field
from datetime import datetime

from app.watcher import start_watcher
from app.photo_events import PhotoAnnouncer
from app.ngrok_manager import start_tunnel, stop_tunnel, normalize_domain, get_tunnel_url, is_active as ngrok_is_active, update_traffic_policy
from app import ngrok_policy
from app import cloudflared_manager
from app import auth, line_bot, photo_metadata
from app.log_store import LogStore, Redactor, LEVEL_ORDER as LOG_LEVEL_ORDER
from app.audit_log import AuditLog, RESULTS as AUDIT_RESULTS
from app.backup_crypto import BackupKeyError
from app.backup_keys import build_key_file, parse_key_file
from app.backup_jobs import BackupBusyError, BackupJobManager
from app.backup import delete_pre_restore_dir, list_pre_restore_dirs, restore_backup, restore_location_problem
from app.restore_jobs import RestoreBusyError, RestoreManager, RestoreWindowExpiredError
from app.services import composite_service, template_service
from app.persistence import atomic_write_bytes, atomic_write_json
from app.runtime_settings import RuntimeSettings, SettingsValidationError
from app.request_limits import RequestBodyLimitMiddleware
from app.config import (
    SYSTEM_ACCESS_SETTING_KEYS,
    AUDIT_LOG_FILE_NAME, AUDIT_LOG_MAX_BYTES, AUDIT_LOG_BACKUP_COUNT, API_ADMIN_AUDIT_ROUTE,
    API_ADMIN_AUDIT_DOWNLOAD_ROUTE, AUDIT_VIEW_DEFAULT_LIMIT, AUDIT_VIEW_MAX_LIMIT, AUDIT_VIEW_QUERY_MAX_LENGTH,
    AUDIT_LOGIN_ROUTE, AUDIT_PATH_PREFIXES, AUDIT_GET_ROUTES, AUDIT_SKIP_ROUTES, AUDIT_SKIP_STATUS,
    AUDIT_ACTION_LABELS,
    NGROK_DEFAULT_PORT,
    APP_TITLE, APP_VERSION, APP_DESCRIPTION,
    TEMPLATE_DIR, INCOMING_DIR, STORAGE_DIR,
    PUBLIC_THEME_PARTIAL, PUBLIC_THEME_PLACEHOLDER,
    BG_DIR, ACCOUNTS_FILE,
    CORS_ORIGINS, CORS_ALLOW_CREDENTIALS, CORS_ALLOW_METHODS, CORS_ALLOW_HEADERS,
    MAX_FILE_SIZE_BYTES, SUPPORTED_IMAGE_FORMATS,
    DEFAULT_REQUEST_BODY_LIMIT_BYTES, MAX_STANDARD_UPLOAD_REQUEST_BYTES,
    MAX_FONT_BATCH_REQUEST_BYTES, MAX_FONT_UPLOAD_FILES, MAX_TEMPLATE_REQUEST_BYTES,
    MAX_COMPOSITE_REQUEST_BYTES,
    FAVICON_ROUTE, ADMIN_FAVICON_ROUTE, ADMIN_FAVICON_STATUS_ROUTE, FAVICON_FILE,
    FAVICON_MEDIA_TYPE, MAX_FAVICON_SIZE_BYTES, MAX_FAVICON_DIMENSION, MAX_FAVICON_REQUEST_BYTES,
    ACCOUNT_PASSWORD_MIN_LENGTH,
    STATIC_INCOMING_ROUTE, STATIC_BG_ROUTE, STATIC_FONTS_ROUTE,
    API_ADMIN_PREFIX, API_AUTH_PREFIX, ADMIN_PAGE_ROUTES,
    SUPER_ADMIN_USERNAME, WS_PHOTO_ROUTE, RESET_FAILURE_PREFIX, AUDIT_BLOCKED_LOGIN_INTERVAL_SECONDS,
    LOG_LEVEL, LOG_FORMAT,
    SESSION_COOKIE_NAME,
    SESSION_COOKIE_MAX_AGE_SECONDS,
    LINE_CONFIG_FILE, PHOTO_CODES_FILE, PUBLIC_BASE_URL,
    NGROK_CONFIG_FILE,
    CLOUDFLARE_CONFIG_FILE, CLOUDFLARED_BIN_DIR, CLOUDFLARE_TUNNEL_MODES, CLOUDFLARE_CLIENT_IP_HEADER,
    CLOUDFLARE_TOKEN_INPUT_MAX_LENGTH, CLOUDFLARE_HOSTNAME_INPUT_MAX_LENGTH,
    NGROK_TRAFFIC_POLICY_FILE, NGROK_TRAFFIC_POLICY_MAX_BYTES,
    THUMB_DIR,
    INDEX_TEXT_FILE, INDEX_TEXT_DEFAULTS, SNOW_EFFECT_MODES,
    FONTS_DIR, FONTS_META_FILE,
    GOOGLE_FONTS, SUPPORTED_FONT_EXTS, MAX_FONT_SIZE_BYTES,
    SECURE_COOKIES, ENABLE_API_DOCS,
    PRODUCTION_MODE, CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME, CSRF_TOKEN_BYTES,
    GALLERY_CONFIG_FILE, GALLERY_CONFIG_DEFAULTS,
    ANNOUNCEMENT_CONFIG_FILE, ANNOUNCEMENT_CONFIG_DEFAULTS, MAX_ANNOUNCEMENT_TEXT_LENGTH,
    WM_FONT_CANDIDATES, WM_FONT_MARKER_NAME,
    LOGIN_RATE_WINDOW, PUBLIC_RATE_WINDOW, TRUSTED_PROXY_IPS,
    PICKUP_PAGE_ROUTE, API_PICKUP_ROUTE, PICKUP_CODE_CHARS, PICKUP_CODE_LENGTHS, PICKUP_CODE_INPUT_MAX_LENGTH,
    PICKUP_CODE_SEPARATORS, PICKUP_NOT_FOUND_DETAIL,
    SCAN_LOG_PATH_MAX_LENGTH, SCAN_LOG_KEY_BYTES,
    SCAN_LOG_DIGEST_BYTES, SCAN_IGNORED_404_PREFIXES,
    THUMB_MAX_CONCURRENCY, THUMB_SIZE, WS_SEND_TIMEOUT, GALLERY_LIST_TTL, STATIC_CACHE_CONTROL, BG_CACHE_CONTROL,
    THUMB_CACHE_CONTROL, TEMPLATE_CACHE_CONTROL, INCOMING_CACHE_CONTROL, PRIVATE_NO_STORE_PREFIXES,
    GZIP_MINIMUM_SIZE, GZIP_EXCLUDED_CONTENT_TYPES,
    PERF_SAMPLE_INTERVAL, PERF_HISTORY_SIZE,
    TEMPLATES_DIR, TEMPLATES_META_FILE, SELFIE_CONFIG_FILE, SELFIE_CONFIG_DEFAULTS,
    API_CUSTOMER_PREFIX, SELFIE_PAGE_ROUTE, TEMPLATE_ID_PREFIX,
    TEMPLATE_MAX_BYTES, TEMPLATE_MAX_SLOTS, TEMPLATE_NAME_MAX_LENGTH,
    COMPOSITE_MAX_UPLOAD_BYTES, COMPOSITE_MAX_CONCURRENCY, COMPOSITE_MAX_REQUEST_PIXELS, COMPOSITE_SLOT_OVERSAMPLE,
    SELFIE_RATE_WINDOW,
    WEBP_FORMAT, WEBP_MEDIA_TYPE, WEBP_EXTENSION, WEBP_METHOD,
    JPEG_FORMAT, JPEG_MEDIA_TYPE, JPEG_EXTENSION, PNG_MEDIA_TYPE, THUMB_JPEG_QUALITY,
    BACKUP_WORK_DIR, BACKUP_FILE_EXTENSION, BACKUP_FILENAME_PREFIX,
    BACKUP_DOWNLOAD_TTL_SECONDS, BACKUP_FREE_SPACE_MARGIN_BYTES, API_ADMIN_BACKUP_ROUTE,
    BACKUP_PASSWORD_MAX_LENGTH, BACKUP_MEDIA_TYPE,
    BACKUP_CANCEL_CONFIRM_HEADER, BACKUP_GUARD_EXEMPT_PREFIXES, BACKUP_HOUSEKEEPING_INTERVAL_SECONDS,
    SYSTEM_SETTINGS_FILE, SYSTEM_SETTING_SPECS, API_ADMIN_SYSTEM_SETTINGS_ROUTE, DIRECT_LOCAL_PROXY_HEADERS, LOOPBACK_HOSTNAMES,
    LOG_FILE_ENABLED, LOG_DIR, LOG_FILE_NAME, LOG_FILE_MAX_BYTES, LOG_FILE_BACKUP_COUNT, LOG_FILE_EXTRA_LOGGERS,
    LOG_VIEW_DEFAULT_LIMIT, LOG_VIEW_MAX_LIMIT, LOG_VIEW_QUERY_MAX_LENGTH, LOG_REDACT_CODE_PATH_PREFIXES,
    API_ADMIN_LOGS_ROUTE, API_ADMIN_LOGS_DOWNLOAD_ROUTE,
    SYSTEM_SETTINGS_RELOAD_INTERVAL_SECONDS,
    BACKUP_KEY_FILE_EXTENSION, BACKUP_KEY_MEDIA_TYPE, BACKUP_KEY_FILE_MAX_BYTES,
    API_ADMIN_RESTORE_ROUTE, API_ADMIN_RESTORE_UPLOAD_ROUTE, API_ADMIN_RESTORE_STATUS_ROUTE,
    BACKUP_RESTORE_MAX_UPLOAD_BYTES, BACKUP_RESTORE_UPLOAD_TTL_SECONDS, BACKUP_RESTORE_DRAIN_SECONDS,
    BACKUP_RESTORE_RETRY_AFTER_SECONDS, BACKUP_RESTORE_FILENAME_HEADER, BACKUP_UPLOAD_WRITE_CHUNK_BYTES,
    HEALTH_LIVE_ROUTE, MAINTENANCE_PAGE_HTML,
    ROBOTS_TXT_ROUTE, ROBOTS_TXT_BODY, X_ROBOTS_TAG, WS_CLOSE_SERVICE_RESTART, WS_CLOSE_TRY_AGAIN_LATER,
)

logging.basicConfig(level=getattr(logging, LOG_LEVEL), format=LOG_FORMAT)
logger = logging.getLogger(__name__)


def _log_secret_values() -> List[str]:
    """日誌中要遮蔽的已知憑證值（環境變數與 storage 中的 LINE／ngrok 設定）。不得在此寫日誌。"""
    values = [os.getenv(name, "") for name in (
        "NGROK_AUTHTOKEN", "NGROK_AUTH_TOKEN", "LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN",
        "PB_INITIAL_ADMIN_PASSWORD", "CLOUDFLARE_TUNNEL_TOKEN",
    )]
    for path, keys in ((LINE_CONFIG_FILE, ("channel_secret", "channel_access_token")),
                       (NGROK_CONFIG_FILE, ("auth_token",)),
                       (CLOUDFLARE_CONFIG_FILE, ("token",))):
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(cfg, dict):
            values.extend(str(cfg.get(key) or "") for key in keys)
    return [value.strip() for value in values if value and value.strip()]


# ── 系統日誌檔（後台「維護 → 系統日誌」檢視與下載；stderr／journald 輸出照舊）──
_log_redactor = Redactor(LOG_REDACT_CODE_PATH_PREFIXES, _log_secret_values)
_log_store = LogStore(
    LOG_DIR, LOG_FILE_NAME, LOG_FILE_MAX_BYTES, LOG_FILE_BACKUP_COUNT, LOG_FORMAT, _log_redactor,
    skip_access_paths=(API_ADMIN_LOGS_ROUTE,),
)
if LOG_FILE_ENABLED:
    if not _log_store.install([logging.getLogger()] + [logging.getLogger(name) for name in LOG_FILE_EXTRA_LOGGERS]):
        logger.warning("⚠ %s；後台將無法檢視系統日誌", _log_store.error)

# ── 後台操作紀錄（安全 → 操作紀錄）：與系統日誌同放在 LOG_DIR，不進備份、不被重置清除 ──
_audit_log = AuditLog(LOG_DIR, AUDIT_LOG_FILE_NAME, AUDIT_LOG_MAX_BYTES, AUDIT_LOG_BACKUP_COUNT)
# 每個請求一份可變的 dict：路由用 _audit_note() 補充操作者（登入）或說明，middleware 寫入時一併記錄。
# BaseHTTPMiddleware 在子工作執行路由，contextvar 本身的重新設定傳不回來，所以改內容而不換物件。
_audit_ctx: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("pb_audit", default=None)


def _audit_note(*, actor: Optional[str] = None, **detail: Any) -> None:
    note = _audit_ctx.get()
    if note is None:
        return
    if actor is not None:
        note["actor"] = actor
    note.setdefault("detail", {}).update(detail)


# ── 後台可即時調整的系統參數（環境變數優先，其次 storage/system_settings.json）──
_runtime_settings = RuntimeSettings(SYSTEM_SETTING_SPECS, SYSTEM_SETTINGS_FILE)


def _setting(key: str) -> Any:
    return _runtime_settings.get(key)


def _apply_runtime_settings() -> None:
    """把需要額外套用的參數同步到對應元件（啟動、儲存、還原與重置後呼叫）。"""
    logging.getLogger().setLevel(getattr(logging, _setting("log_level")))
    _restore_jobs.window_seconds = _setting("backup_restore_window_seconds")


# ── IP 速率限制（取件查詢與照片；自拍頁版型）：分開計數，互不佔用 ─────
_code_request_log: Dict[str, List[float]] = defaultdict(list)
_template_request_log: Dict[str, List[float]] = defaultdict(list)
# 取件碼輸入錯誤紀錄與暫停查詢（來源 IP → 時間戳 / 解除時間）
_pickup_fail_log: Dict[str, List[float]] = {}
_pickup_blocked_until: Dict[str, float] = {}

# ── IP 速率限制（防止分散式暴力破解登入）────────────────────────
_login_request_log: Dict[str, List[float]] = defaultdict(list)

# ── IP 速率限制（客戶自拍合成屬 CPU 密集操作）───────────────────
_selfie_request_log: Dict[str, List[float]] = defaultdict(list)
_composite_semaphore = asyncio.Semaphore(COMPOSITE_MAX_CONCURRENCY)

# ── 敏感路徑與異常 404 探測 ──────────────────────────────────
_scan_request_log: Dict[str, List[float]] = {}
_scan_blocked_until: Dict[str, float] = {}
_scan_log_key = secrets.token_bytes(SCAN_LOG_KEY_BYTES)
_csrf_key = secrets.token_bytes(CSRF_TOKEN_BYTES)

# ── 後台加密備份 ───────────────────────────────────────────────
_backup_jobs = BackupJobManager(
    BACKUP_WORK_DIR,
    STORAGE_DIR,
    ttl_seconds=BACKUP_DOWNLOAD_TTL_SECONDS,
    free_space_margin=BACKUP_FREE_SPACE_MARGIN_BYTES,
    filename_prefix=BACKUP_FILENAME_PREFIX,
    extension=BACKUP_FILE_EXTENSION,
    key_extension=BACKUP_KEY_FILE_EXTENSION,
)


_restore_jobs = RestoreManager(
    BACKUP_WORK_DIR, BACKUP_RESTORE_UPLOAD_TTL_SECONDS,
    window_seconds=_setting("backup_restore_window_seconds"),
)
_apply_runtime_settings()
# 還原期間的維護模式：除還原狀態與存活檢查外，所有 HTTP 請求回傳 503
_maintenance_active = False
_inflight_requests = 0
_restore_task: Optional["asyncio.Task[None]"] = None


@functools.lru_cache(maxsize=8)
def _trusted_proxy_networks(entries: Tuple[str, ...]) -> Tuple[Any, ...]:
    networks = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue  # 非 IP 的項目（例如測試用的主機名稱）只做字串比對
    return tuple(networks)


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _tunnel_running() -> bool:
    """後台啟動的 ngrok 或 Cloudflare Tunnel 正在執行（兩者都從本機 loopback 轉送）。"""
    return ngrok_is_active() or cloudflared_manager.is_running()


def _active_tunnel_url() -> Optional[str]:
    """目前執行中通道的公開網址（ngrok 與 Cloudflare Tunnel 不會同時執行）。"""
    if ngrok_is_active():
        return get_tunnel_url()
    return cloudflared_manager.get_tunnel_url()


def _is_trusted_proxy(host: str) -> bool:
    # 後台啟動的 ngrok／cloudflared 從本機 loopback 轉送，並且一定會在 X-Forwarded-For 最後「附加」
    # 客人真實 IP（ngrok 官方文件；Cloudflare 文件與 cloudflared 實測相同），所以通道執行期間
    # 自動信任 loopback，不必另外設定 TRUSTED_PROXY_IPS。
    if _tunnel_running() and _is_loopback(host):
        return True
    if not TRUSTED_PROXY_IPS:
        return False
    if host in TRUSTED_PROXY_IPS:
        return True
    return _ip_in_networks(host, _trusted_proxy_networks(tuple(sorted(TRUSTED_PROXY_IPS))))


def _get_client_ip(request: Request | WebSocket) -> str:
    """客人的 IP：只有 TCP 連線來自可信代理（TRUSTED_PROXY_IPS，可用 IP 或 CIDR）時才看 X-Forwarded-For。

    從 X-Forwarded-For 的右邊往左找第一個不是可信代理的位址。最左邊的值是客人自己能填的，
    代理若是「附加」而非覆寫，取最左邊就能被偽造；從右邊取在覆寫與附加兩種代理下都正確。
    未設定 TRUSTED_PROXY_IPS 時（預設）直接使用 TCP 遠端位址。
    """
    client_host = request.client.host if request.client else ""
    if _is_trusted_proxy(client_host):
        hops = [
            hop.strip()
            for header in request.headers.getlist("x-forwarded-for")
            for hop in header.split(",")
            if hop.strip()
        ]
        for hop in reversed(hops):
            if not _is_trusted_proxy(hop):
                return hop
        if hops:
            return hops[0]
        # Cloudflare 一定會送 Cf-Connecting-Ip；X-Forwarded-For 被移除時（例如 Cloudflare 的
        # 「Remove visitor IP headers」轉換規則或中間代理只保留 CF 標頭）才改用它。
        # 有 X-Forwarded-For 時不看它：同一台機器上的 ngrok 會原樣轉送訪客自己填的 Cf-Connecting-Ip。
        cf_ip = request.headers.get(CLOUDFLARE_CLIENT_IP_HEADER, "").strip()
        try:
            return str(ipaddress.ip_address(cf_ip))
        except ValueError:
            pass
    return client_host or "unknown"


def _rate_limit_key(ip: str) -> str:
    """速率限制與掃描封鎖的計數單位：IPv6 以 /64 網段計（一般用戶就分到一整個 /64，可任意換位址）。"""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 6:
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


@functools.lru_cache(maxsize=8)
def _parse_networks(values: Tuple[str, ...]) -> Tuple[Any, ...]:
    return tuple(ipaddress.ip_network(value, strict=False) for value in values)


def _is_direct_local_request(request: Request | WebSocket) -> bool:
    """在伺服器本機直接開啟（TCP 來源為 loopback 且未經任何代理或通道）。

    ngrok 與反向代理同樣從本機連進來，但一定會加上轉送標頭，因此不算本機直接開啟。
    """
    client_host = request.client.host if request.client else ""
    if not _is_loopback(client_host):
        return False
    return not any(header in request.headers for header in DIRECT_LOCAL_PROXY_HEADERS)


def _forwarded_ip_ignored(request: Request | WebSocket) -> bool:
    """請求經本機的代理或通道（例如另外執行的 ngrok）轉送，但 loopback 不在可信代理內，
    所以客人的真實 IP 被忽略、所有人都會被當成 127.0.0.1。"""
    client_host = request.client.host if request.client else ""
    return (
        _is_loopback(client_host)
        and ("x-forwarded-for" in request.headers or CLOUDFLARE_CLIENT_IP_HEADER in request.headers)
        and not _is_trusted_proxy(client_host)
    )


_forwarded_ip_warning_logged = False


def _warn_if_forwarded_ip_ignored(request: Request | WebSocket) -> None:
    global _forwarded_ip_warning_logged
    if _forwarded_ip_warning_logged or not _forwarded_ip_ignored(request):
        return
    _forwarded_ip_warning_logged = True
    logger.warning(
        "收到經本機代理、ngrok 或 cloudflared 轉送的請求，但 TRUSTED_PROXY_IPS 未包含 loopback，"
        "所有訪客都會被當成 127.0.0.1（共用速率限制與掃描封鎖）。"
        "若另外執行的 ngrok、cloudflared 或反向代理跑在同一台機器，請設定 TRUSTED_PROXY_IPS=127.0.0.1,::1"
    )


def _ip_in_networks(ip: str, networks: Tuple[Any, ...]) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(address in network for network in networks)


def _admin_ip_allowed(request: Request | WebSocket) -> bool:
    networks = _parse_networks(tuple(_setting("admin_allowed_networks")))
    if not networks:
        return True
    # 救援通道：白名單設錯時，仍可在伺服器本機直接開啟後台修正
    if _is_direct_local_request(request):
        return True
    return _ip_in_networks(_get_client_ip(request), networks)


def _origin_allowed(request: Request | WebSocket, trusted_origins: Optional[List[str]] = None) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if trusted_origins is None:
        trusted_origins = _setting("csrf_trusted_origins")
    allowed = set(trusted_origins)
    for base_url in (PUBLIC_BASE_URL, _active_tunnel_url()):
        parsed = urlsplit(base_url or "")
        if parsed.scheme in ("http", "https") and parsed.netloc:
            allowed.add(f"{parsed.scheme}://{parsed.netloc}")
    if not PRODUCTION_MODE or (
        # 救援通道：在伺服器本機或經 ssh -L 通道以 localhost 開啟後台時，信任這個本機網址
        # （只限 loopback 主機名稱，避免 DNS rebinding 借用任意 Host）
        _is_direct_local_request(request) and request.url.hostname in LOOPBACK_HOSTNAMES
    ):
        scheme = "https" if request.url.scheme in ("https", "wss") else "http"
        allowed.add(f"{scheme}://{request.url.netloc}")
    return origin in allowed


def _csrf_token(request: Request) -> Optional[str]:
    session = request.cookies.get(SESSION_COOKIE_NAME)
    if session and auth.validate_session(session, touch=False):
        credential = f"session:{session}"
    else:
        cookie = request.cookies.get(CSRF_COOKIE_NAME)
        if not cookie:
            return None
        credential = f"anonymous:{cookie}"
    return hmac.new(_csrf_key, credential.encode("utf-8"), hashlib.sha256).hexdigest()


def _is_admin_path(path: str) -> bool:
    return (
        path in ADMIN_PAGE_ROUTES
        or path == API_AUTH_PREFIX
        or path.startswith(API_AUTH_PREFIX + "/")
        or path == API_ADMIN_PREFIX
        or path.startswith(API_ADMIN_PREFIX + "/")
        or path == STATIC_INCOMING_ROUTE
        or path.startswith(STATIC_INCOMING_ROUTE + "/")
    )


def _normalize_scan_path(path: str) -> str:
    return posixpath.normpath(re.sub(r"/+", "/", path)).lower()


def _is_sensitive_scan_path(path: str, patterns: Optional[List[str]] = None) -> bool:
    for pattern in (_setting("scan_sensitive_paths") if patterns is None else patterns):
        if pattern.endswith("*"):
            if path.startswith(pattern[:-1]):
                return True
        elif path == pattern or path.startswith(pattern + "/"):
            return True
    return False


def _is_nested_sensitive_scan_path(path: str, request: Request) -> bool:
    if not any(path.endswith(suffix) for suffix in _setting("scan_nested_sensitive_suffixes")):
        return False
    if any(path == prefix or path.startswith(prefix + "/") for prefix in SCAN_IGNORED_404_PREFIXES):
        return False
    for route in request.app.router.routes:
        if isinstance(route, Mount) and isinstance(route.app, StaticFiles):
            prefix = _normalize_scan_path(route.path)
            if path == prefix or path.startswith(prefix + "/"):
                return False
        if route.matches(request.scope)[0] != Match.NONE:
            return False
    return True


def _scan_is_blocked(ip: str, now: float) -> bool:
    blocked_until = _scan_blocked_until.get(ip)
    if blocked_until is None:
        return False
    if blocked_until > now:
        return True
    del _scan_blocked_until[ip]
    return False


def _record_scan_probe(ip: str, path: str, now: float) -> bool:
    if _scan_is_blocked(ip, now):
        return True
    cutoff = now - _setting("scan_detect_window_seconds")
    timestamps = [timestamp for timestamp in _scan_request_log.get(ip, []) if timestamp > cutoff]
    timestamps.append(now)
    if len(timestamps) >= _setting("scan_block_threshold"):
        block_seconds = _setting("scan_block_duration_seconds")
        _scan_request_log.pop(ip, None)
        _scan_blocked_until[ip] = now + block_seconds
        ip_id = hashlib.blake2s(ip.encode("utf-8"), key=_scan_log_key, digest_size=SCAN_LOG_DIGEST_BYTES).hexdigest()
        logger.warning(
            "掃描偵測：來源=%s 路徑=%r 封鎖=%s 秒",
            ip_id, path[:SCAN_LOG_PATH_MAX_LENGTH], block_seconds,
        )
        return True
    _scan_request_log[ip] = timestamps
    return False


def _cleanup_scan_records(now: float) -> None:
    cutoff = now - _setting("scan_detect_window_seconds")
    for ip, timestamps in list(_scan_request_log.items()):
        fresh = [timestamp for timestamp in timestamps if timestamp > cutoff]
        if fresh:
            _scan_request_log[ip] = fresh
        else:
            del _scan_request_log[ip]
    for ip, blocked_until in list(_scan_blocked_until.items()):
        if blocked_until <= now:
            del _scan_blocked_until[ip]


def _scan_block_response(ip: str, now: float) -> JSONResponse:
    remaining = max(1, math.ceil(_scan_blocked_until[ip] - now))
    return JSONResponse(
        status_code=429,
        content={"detail": "請求過於頻繁，請稍後再試"},
        headers={"Retry-After": str(remaining)},
    )


def _allow_request(log: Dict[str, List[float]], ip: str, limit: int, window: float) -> bool:
    """滑動視窗速率限制：window 秒內未達 limit 次就記一次並放行。"""
    key = _rate_limit_key(ip)
    now = time.monotonic()
    recent = [t for t in log.get(key, ()) if t > now - window]
    allowed = len(recent) < limit
    if allowed:
        recent.append(now)
    log[key] = recent
    return allowed


def _check_login_rate_limit(ip: str) -> bool:
    return _allow_request(_login_request_log, ip, _setting("login_rate_limit"), LOGIN_RATE_WINDOW)


def _check_selfie_rate_limit(ip: str) -> bool:
    return _allow_request(_selfie_request_log, ip, _setting("selfie_rate_limit"), SELFIE_RATE_WINDOW)


def _check_code_rate_limit(ip: str) -> bool:
    return _allow_request(_code_request_log, ip, _setting("public_rate_limit"), PUBLIC_RATE_WINDOW)


def _check_template_rate_limit(ip: str) -> bool:
    return _allow_request(_template_request_log, ip, _setting("public_rate_limit"), PUBLIC_RATE_WINDOW)


# ── 取件碼字元表（移除易混淆字元 0/O/1/I）───────────────────
_CODE_CHARS = PICKUP_CODE_CHARS
_CODE_CHAR_SET = frozenset(PICKUP_CODE_CHARS)
_CODE_SEPARATORS = str.maketrans("", "", PICKUP_CODE_SEPARATORS)


def _generate_code(length: int = 6) -> str:
    return "".join(secrets.choice(_CODE_CHARS) for _ in range(length))


def _normalize_pickup_code(raw: Any) -> Optional[str]:
    """把使用者輸入轉成標準取件碼；格式不符一律回傳 None（白名單：只接受取件碼字元表與既定長度）。

    全形英數會先轉半形（手機中文輸入法常打出全形），其餘任何字元（引號、斜線、%、控制字元、
    其他語言文字）都直接拒絕，所以後續查表、組網址、放進 HTML 的值只可能是取件碼字元。
    """
    if not isinstance(raw, str) or len(raw) > PICKUP_CODE_INPUT_MAX_LENGTH:
        return None
    halfwidth = "".join(
        chr(ord(ch) - 0xFEE0) if "\uff01" <= ch <= "\uff5e" else ch for ch in raw
    )
    stripped = halfwidth.translate(_CODE_SEPARATORS)
    if not stripped.isascii():  # 先擋非 ASCII，避免 "ſ".upper() == "S" 之類的 Unicode 大小寫轉換
        return None
    code = stripped.upper()
    if len(code) not in PICKUP_CODE_LENGTHS or not all(ch in _CODE_CHAR_SET for ch in code):
        return None
    return code


def _pickup_block_remaining(ip: str, now: float) -> int:
    """回傳這個來源還要被暫停取件幾秒；0 代表沒有被暫停。"""
    blocked_until = _pickup_blocked_until.get(ip)
    if blocked_until is None:
        return 0
    if blocked_until > now:
        return max(1, math.ceil(blocked_until - now))
    del _pickup_blocked_until[ip]
    return 0


def _record_pickup_failure(ip: str, now: float) -> None:
    cutoff = now - _setting("pickup_fail_window_seconds")
    failures = [t for t in _pickup_fail_log.get(ip, []) if t > cutoff]
    failures.append(now)
    if len(failures) >= _setting("pickup_fail_limit"):
        block_seconds = _setting("pickup_block_duration_seconds")
        _pickup_fail_log.pop(ip, None)
        _pickup_blocked_until[ip] = now + block_seconds
        ip_id = hashlib.blake2s(ip.encode("utf-8"), key=_scan_log_key, digest_size=SCAN_LOG_DIGEST_BYTES).hexdigest()
        logger.warning("取件碼錯誤次數過多：來源=%s 暫停取件=%s 秒", ip_id, block_seconds)
        return
    _pickup_fail_log[ip] = failures


def _cleanup_pickup_records(now: float) -> None:
    cutoff = now - _setting("pickup_fail_window_seconds")
    for ip, failures in list(_pickup_fail_log.items()):
        fresh = [t for t in failures if t > cutoff]
        if fresh:
            _pickup_fail_log[ip] = fresh
        else:
            del _pickup_fail_log[ip]
    for ip, blocked_until in list(_pickup_blocked_until.items()):
        if blocked_until <= now:
            del _pickup_blocked_until[ip]


class _PickupNotFound(Exception):
    """取件碼格式不符、不存在或照片已不在：對外一律同一種回應，不透露是哪一種。"""


def _resolve_pickup_code(request: Request, raw_code: Any) -> Tuple[str, Path]:
    """所有公開取件入口（網頁輸入、/download、/api/photo、LINE 以外）共用的查詢流程。

    順序：被暫停 → 429；超過每分鐘查詢次數 → 429；格式或查無 → 記一次錯誤並拋 _PickupNotFound。
    成功查詢不會清除錯誤紀錄，避免攻擊者夾帶自己的有效取件碼重設計數。
    """
    ip = _rate_limit_key(_get_client_ip(request))
    now = time.monotonic()
    remaining = _pickup_block_remaining(ip, now)
    if remaining:
        raise HTTPException(
            status_code=429, detail="取件碼錯誤次數過多，請稍後再試",
            headers={"Retry-After": str(remaining)},
        )
    if not _check_code_rate_limit(ip):
        raise HTTPException(status_code=429, detail="請求過於頻繁，請稍後再試")
    code = _normalize_pickup_code(raw_code)
    filename = _code_to_file.get(code) if code else None
    if filename:
        file_path = INCOMING_DIR / filename
        try:
            file_path.resolve().relative_to(INCOMING_DIR.resolve())
        except ValueError:
            file_path = None
        if file_path is not None and file_path.is_file():
            return code, file_path
    _record_pickup_failure(ip, now)
    raise _PickupNotFound()


# ── 取件碼儲存（filename → code）────────────────────────────
_photo_codes: Dict[str, str] = {}   # filename → code
_code_to_file: Dict[str, str] = {}  # code → filename（反向查表）


def _load_photo_codes() -> None:
    global _photo_codes, _code_to_file
    if PHOTO_CODES_FILE.exists():
        try:
            photo_codes = json.loads(PHOTO_CODES_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("取件碼資料無法讀取，拒絕重新指派: %s", exc)
            raise RuntimeError("取件碼資料無法讀取，請先從備份復原") from exc
        if (
            not isinstance(photo_codes, dict)
            or any(not isinstance(name, str) or not isinstance(code, str) for name, code in photo_codes.items())
            or len(set(photo_codes.values())) != len(photo_codes)
        ):
            logger.error("取件碼資料格式無效，拒絕重新指派")
            raise RuntimeError("取件碼資料格式無效，請先從備份復原")
        _photo_codes = photo_codes
        _code_to_file = {code: name for name, code in _photo_codes.items()}


def _save_photo_codes() -> None:
    atomic_write_json(PHOTO_CODES_FILE, _photo_codes, indent=None)


def _assign_code(filename: str) -> str:
    if filename in _photo_codes:
        return _photo_codes[filename]
    for length in (6,) * 20 + (8,) * 20:
        code = _generate_code(length)
        if code not in _code_to_file:
            _photo_codes[filename] = code
            _code_to_file[code] = filename
            try:
                _save_photo_codes()
            except Exception:
                _photo_codes.pop(filename, None)
                _code_to_file.pop(code, None)
                raise
            return code
    raise RuntimeError("無法產生唯一取件碼")


def _lookup_code(code: str) -> Optional[str]:
    """LINE Bot 用：與網頁取件相同的格式白名單（只多擋掉不可能存在的輸入，查得到的結果不變）。

    LINE 會把使用者輸入原樣放進取件網址，所以這裡只接受本身就是標準格式的輸入（不做容錯正規化）。
    """
    stripped = code.strip().upper()
    if _normalize_pickup_code(stripped) != stripped:
        return None
    return _code_to_file.get(stripped)


def _assign_codes_for_existing_incoming() -> None:
    """啟動時為 incoming 目錄中尚未有取件碼的照片補碼。"""
    try:
        assigned = 0
        for p in INCOMING_DIR.iterdir():
            if p.suffix.lower() in SUPPORTED_IMAGE_FORMATS and p.name not in _photo_codes:
                _assign_code(p.name)
                assigned += 1
        if assigned:
            logger.info(f"✓ 已為 {assigned} 張現有照片補發取件碼")
    except Exception as e:
        logger.error("補發取件碼失敗，停止啟動以避免取件碼遺失: %s", e)
        raise RuntimeError("無法為現有照片安全補發取件碼") from e


# ── ngrok Token 儲存（優先序低於環境變數 NGROK_AUTHTOKEN）────
def _load_ngrok_token() -> Optional[str]:
    env_token = os.getenv("NGROK_AUTHTOKEN") or os.getenv("NGROK_AUTH_TOKEN")
    if env_token:
        return env_token
    if NGROK_CONFIG_FILE.exists():
        try:
            cfg = json.loads(NGROK_CONFIG_FILE.read_text(encoding="utf-8"))
            return cfg.get("auth_token") or None
        except Exception:
            pass
    return None


def _read_ngrok_config() -> Dict[str, Any]:
    if NGROK_CONFIG_FILE.exists():
        try:
            cfg = json.loads(NGROK_CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                return cfg
        except Exception:
            pass
    return {}


def _write_ngrok_config(cfg: Dict[str, Any]) -> None:
    atomic_write_json(NGROK_CONFIG_FILE, cfg, indent=None)
    _log_redactor.invalidate_secrets()


def _save_ngrok_token(auth_token: str) -> None:
    cfg = _read_ngrok_config()
    cfg["auth_token"] = auth_token
    _write_ngrok_config(cfg)


# ── ngrok 自訂網域（優先序低於環境變數 NGROK_DOMAIN）────
def _load_ngrok_domain() -> Optional[str]:
    env_domain = os.getenv("NGROK_DOMAIN", "").strip()
    if env_domain:
        try:
            return normalize_domain(env_domain)
        except ValueError:
            logger.warning("⚠️ NGROK_DOMAIN 格式不正確，已忽略")
    try:
        return normalize_domain(_read_ngrok_config().get("domain"))
    except ValueError:
        return None


def _save_ngrok_domain(domain: Optional[str]) -> None:
    cfg = _read_ngrok_config()
    if domain:
        cfg["domain"] = domain
    else:
        cfg.pop("domain", None)
    _write_ngrok_config(cfg)


# ── Cloudflare Tunnel 設定（Token 優先序低於環境變數 CLOUDFLARE_TUNNEL_TOKEN）────
def _read_cloudflare_config() -> Dict[str, Any]:
    try:
        cfg = json.loads(CLOUDFLARE_CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _write_cloudflare_config(cfg: Dict[str, Any]) -> None:
    atomic_write_json(CLOUDFLARE_CONFIG_FILE, cfg, indent=None)
    _log_redactor.invalidate_secrets()


def _cloudflare_env_token() -> Optional[str]:
    try:
        return cloudflared_manager.normalize_token(os.getenv("CLOUDFLARE_TUNNEL_TOKEN"))
    except ValueError:
        logger.warning("⚠️ CLOUDFLARE_TUNNEL_TOKEN 格式不正確，已忽略")
        return None


def _cloudflare_env_hostname() -> Optional[str]:
    try:
        return cloudflared_manager.normalize_hostname(os.getenv("CLOUDFLARE_TUNNEL_HOSTNAME"))
    except ValueError:
        logger.warning("⚠️ CLOUDFLARE_TUNNEL_HOSTNAME 格式不正確，已忽略")
        return None


def _cloudflare_settings() -> Tuple[str, Optional[str], Optional[str]]:
    """(模式, Token, 公開網域)；環境變數優先。有 Token 環境變數時預設為具名通道。"""
    cfg = _read_cloudflare_config()
    env_token = _cloudflare_env_token()
    token = env_token
    if token is None:
        try:
            token = cloudflared_manager.normalize_token(cfg.get("token"))
        except ValueError:
            token = None
    hostname = _cloudflare_env_hostname()
    if hostname is None:
        try:
            hostname = cloudflared_manager.normalize_hostname(cfg.get("hostname"))
        except ValueError:
            hostname = None
    mode = cfg.get("mode")
    if mode not in CLOUDFLARE_TUNNEL_MODES:
        mode = "token" if env_token else "quick"
    return mode, token, hostname


# ── LINE BOT 設定儲存 ────────────────────────────────────────
def _load_line_config() -> Optional[Dict[str, str]]:
    # 環境變數優先序高於 JSON 檔案（適合生產部署，避免 token 明文落盤）
    env_secret = os.getenv("LINE_CHANNEL_SECRET", "").strip()
    env_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    if env_secret and env_token:
        return {"channel_secret": env_secret, "channel_access_token": env_token}
    if LINE_CONFIG_FILE.exists():
        try:
            cfg = json.loads(LINE_CONFIG_FILE.read_text(encoding="utf-8"))
            if cfg.get("channel_secret") and cfg.get("channel_access_token"):
                return cfg
        except Exception:
            pass
    return None


def _save_line_config(channel_secret: str, channel_access_token: str) -> None:
    atomic_write_json(
        LINE_CONFIG_FILE,
        {"channel_secret": channel_secret, "channel_access_token": channel_access_token},
        indent=None,
    )
    _log_redactor.invalidate_secrets()


def _load_fonts_meta() -> List[Dict]:
    if FONTS_META_FILE.exists():
        try:
            return json.loads(FONTS_META_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def _save_fonts_meta(fonts: List[Dict]) -> None:
    atomic_write_json(FONTS_META_FILE, fonts)


_gallery_config_cache: Optional[Dict[str, Any]] = None


def _load_gallery_config() -> Dict[str, Any]:
    global _gallery_config_cache
    if _gallery_config_cache is not None:
        return dict(_gallery_config_cache)
    if GALLERY_CONFIG_FILE.exists():
        try:
            saved = json.loads(GALLERY_CONFIG_FILE.read_text(encoding="utf-8"))
            _gallery_config_cache = {**GALLERY_CONFIG_DEFAULTS, **{k: v for k, v in saved.items() if k in GALLERY_CONFIG_DEFAULTS}}
            return dict(_gallery_config_cache)
        except Exception:
            pass
    _gallery_config_cache = dict(GALLERY_CONFIG_DEFAULTS)
    return dict(_gallery_config_cache)


def _save_gallery_config(data: Dict[str, Any]) -> None:
    global _gallery_config_cache
    atomic_write_json(GALLERY_CONFIG_FILE, data)
    _gallery_config_cache = dict(data)


_announcement_config_cache: Optional[Dict[str, Any]] = None


_announcement_markdown = MarkdownIt("default", {"html": True}).enable(["table", "strikethrough"])
_ANNOUNCEMENT_HTML_TAGS = {
    "a", "blockquote", "br", "code", "del", "em", "h1", "h2", "h3", "h4",
    "h5", "h6", "hr", "img", "li", "ol", "p", "pre", "s", "strong",
    "table", "tbody", "td", "th", "thead", "tr", "ul",
}


def _load_announcement_config() -> Dict[str, Any]:
    global _announcement_config_cache
    if _announcement_config_cache is not None:
        return dict(_announcement_config_cache)

    try:
        raw = ANNOUNCEMENT_CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        _announcement_config_cache = dict(ANNOUNCEMENT_CONFIG_DEFAULTS)
        return dict(_announcement_config_cache)
    except OSError as exc:
        logger.exception("讀取系統公告設定失敗")
        raise RuntimeError("讀取系統公告設定失敗") from exc

    try:
        saved = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.exception("系統公告設定檔格式錯誤")
        raise RuntimeError("系統公告設定檔格式錯誤") from exc
    if not isinstance(saved, dict):
        raise RuntimeError("系統公告設定檔格式錯誤")

    enabled = saved.get("enabled", ANNOUNCEMENT_CONFIG_DEFAULTS["enabled"])
    content = saved.get("content", ANNOUNCEMENT_CONFIG_DEFAULTS["content"])
    if type(enabled) is not bool or not isinstance(content, str) or len(content) > MAX_ANNOUNCEMENT_TEXT_LENGTH:
        raise RuntimeError("系統公告設定檔內容無效")

    _announcement_config_cache = {"enabled": enabled, "content": content}
    return dict(_announcement_config_cache)


def _save_announcement_config(data: Dict[str, Any]) -> None:
    global _announcement_config_cache
    atomic_write_json(ANNOUNCEMENT_CONFIG_FILE, data)
    _announcement_config_cache = dict(data)


def _announcement_allowed_attribute(tag: str, name: str, value: str) -> bool:
    if tag == "a":
        return name in {"href", "title"}
    if tag == "img":
        if name in {"alt", "title"}:
            return True
        if name == "src":
            parsed = urlsplit(value)
            return (
                value.startswith("/")
                and not value.startswith("//")
                and "\\" not in value
                and not parsed.scheme
                and not parsed.netloc
            )
    return False


def _render_announcement_markdown(content: str) -> str:
    rendered = _announcement_markdown.render(content)
    return bleach.clean(
        rendered,
        tags=_ANNOUNCEMENT_HTML_TAGS,
        attributes=_announcement_allowed_attribute,
        protocols={"http", "https", "mailto"},
        strip=True,
        strip_comments=True,
    )


# ── 自拍活動設定與模板中繼資料（write-through 記憶體快取）────
_selfie_config_cache: Optional[Dict[str, Any]] = None
_templates_cache: Optional[Dict[str, Dict[str, Any]]] = None
_TEMPLATE_ID_RE = re.compile(rf"^{re.escape(TEMPLATE_ID_PREFIX)}[0-9a-f]{{12}}$")


def _load_selfie_config() -> Dict[str, Any]:
    global _selfie_config_cache
    if _selfie_config_cache is None:
        cfg = dict(SELFIE_CONFIG_DEFAULTS)
        if SELFIE_CONFIG_FILE.exists():
            try:
                saved = json.loads(SELFIE_CONFIG_FILE.read_text(encoding="utf-8"))
                cfg.update({k: v for k, v in saved.items() if k in SELFIE_CONFIG_DEFAULTS})
            except Exception:
                pass
        _selfie_config_cache = cfg
    return dict(_selfie_config_cache)


def _save_selfie_config(data: Dict[str, Any]) -> None:
    global _selfie_config_cache
    atomic_write_json(SELFIE_CONFIG_FILE, data)
    _selfie_config_cache = dict(data)


def _load_templates() -> Dict[str, Dict[str, Any]]:
    global _templates_cache
    if _templates_cache is None:
        loaded: Dict[str, Dict[str, Any]] = {}
        if TEMPLATES_META_FILE.exists():
            try:
                loaded = json.loads(TEMPLATES_META_FILE.read_text(encoding="utf-8"))
            except Exception as e:
                logger.warning(f"⚠️ 模板資料讀取失敗: {e}")
        _templates_cache = loaded
    return _templates_cache


def _save_templates(data: Dict[str, Dict[str, Any]]) -> None:
    global _templates_cache
    atomic_write_json(TEMPLATES_META_FILE, data)
    _templates_cache = data


def _get_template_or_404(template_id: str) -> Dict[str, Any]:
    tpl = _load_templates().get(template_id) if _TEMPLATE_ID_RE.match(template_id) else None
    if tpl is None:
        raise HTTPException(status_code=404, detail="找不到模板")
    return tpl


def _template_path(template_id: str) -> Path:
    path = (TEMPLATES_DIR / f"{template_id}.png").resolve()
    path.relative_to(TEMPLATES_DIR.resolve())
    return path


def _invalidate_public_thumbs() -> None:
    """刪除所有公開縮圖快取（浮水印文字變更後呼叫）。"""
    try:
        for pattern in (f"pub_*{WEBP_EXTENSION}", f"pub_*{JPEG_EXTENSION}"):
            for p in THUMB_DIR.glob(pattern):
                try:
                    p.unlink()
                except OSError:
                    pass
    except Exception as e:
        logger.warning(f"⚠️ 清除公開縮圖快取失敗: {e}")


def _wm_font_id() -> str:
    paths = _wm_font_paths()
    return paths[0] if paths else ""


def _wm_version(wm_text: str) -> str:
    return hashlib.md5(f"{wm_text}|{_wm_font_id()}".encode()).hexdigest()[:8]


def _sync_wm_font_cache() -> None:
    """浮水印字型改變（例如安裝 CJK 字型）時，清除以舊字型產生的公開縮圖快取。"""
    marker = THUMB_DIR / WM_FONT_MARKER_NAME
    try:
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        current = _wm_font_id()
        previous = marker.read_text(encoding="utf-8") if marker.exists() else None
        if previous != current:
            _invalidate_public_thumbs()
            marker.write_text(current, encoding="utf-8")
    except Exception as e:
        logger.warning(f"⚠️ 同步浮水印字型快取失敗: {e}")


def _load_index_text() -> Dict[str, Any]:
    if INDEX_TEXT_FILE.exists():
        try:
            saved = json.loads(INDEX_TEXT_FILE.read_text(encoding="utf-8"))
            result: Dict[str, Any] = {**INDEX_TEXT_DEFAULTS, **{k: v for k, v in saved.items() if k in INDEX_TEXT_DEFAULTS}}
        except Exception:
            result = dict(INDEX_TEXT_DEFAULTS)
    else:
        result = dict(INDEX_TEXT_DEFAULTS)

    font = result.get("font", INDEX_TEXT_DEFAULTS["font"])
    if font in GOOGLE_FONTS:
        result["font_source"] = "google"
    else:
        font_info = next((f for f in _load_fonts_meta() if f["family"] == font), None)
        if font_info:
            result["font_source"] = "custom"
            result["font_file"]   = f"{STATIC_FONTS_ROUTE}/{font_info['filename']}"
            result["font_format"] = font_info["format"]
        else:
            result["font"] = INDEX_TEXT_DEFAULTS["font"]
            result["font_source"] = "google"

    if result.get("snow_effect") not in SNOW_EFFECT_MODES:
        result["snow_effect"] = INDEX_TEXT_DEFAULTS["snow_effect"]
    return result


def _save_index_text(data: Dict[str, str]) -> None:
    atomic_write_json(INDEX_TEXT_FILE, data)


def _get_public_base_url() -> str:
    url = _active_tunnel_url()
    if url:
        return url.rstrip("/")
    url = PUBLIC_BASE_URL.rstrip("/") if PUBLIC_BASE_URL else ""
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def _init_line_bot(cfg: Dict[str, str]) -> None:
    try:
        line_bot.init(
            channel_secret=cfg["channel_secret"],
            channel_access_token=cfg["channel_access_token"],
            code_lookup=_lookup_code,
            get_base_url=_get_public_base_url,
        )
    except Exception as e:
        logger.warning(f"⚠️ LINE BOT 初始化失敗: {e}")


# ==================== WebSocket 連接管理 ====================

class ConnectionManager:
    def __init__(self):
        self.active_connections: set[WebSocket] = set()
        self._connection_users: Dict[WebSocket, str] = {}
        self._connection_sessions: Dict[WebSocket, str] = {}

    async def connect(self, websocket: WebSocket, username: str, session_token: str) -> None:
        await websocket.accept()
        self.active_connections.add(websocket)
        self._connection_users[websocket] = username
        self._connection_sessions[websocket] = session_token
        logger.info(f"🔗 新 WebSocket 連接 (總連接數: {len(self.active_connections)})")

    def disconnect(self, websocket: WebSocket) -> None:
        self.active_connections.discard(websocket)
        self._connection_users.pop(websocket, None)
        self._connection_sessions.pop(websocket, None)
        logger.info(f"🔌 WebSocket 斷線 (剩餘: {len(self.active_connections)})")

    async def disconnect_user(self, username: str) -> None:
        await self._close_connections([
            connection for connection, connected_user in self._connection_users.items()
            if connected_user == username
        ])

    async def disconnect_session(self, session_token: str) -> None:
        await self._close_connections([
            connection for connection, token in self._connection_sessions.items()
            if token == session_token
        ])

    async def _close_connections(self, connections: List[WebSocket], code: int = 1008) -> None:
        for connection in connections:
            self.disconnect(connection)
            try:
                await connection.close(code=code)
            except Exception as exc:
                logger.debug("WebSocket close failed during session revocation: %s", exc)

    async def disconnect_all(self) -> None:
        # 1012 Service Restart：前端會稍後重連，不視為登出
        await self._close_connections(list(self.active_connections), code=WS_CLOSE_SERVICE_RESTART)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        connections = list(self.active_connections)

        async def _send(conn: WebSocket) -> Optional[WebSocket]:
            if not auth.validate_session(self._connection_sessions.get(conn), touch=False):
                await self._close_connections([conn])
                return None
            try:
                await asyncio.wait_for(conn.send_json(message), timeout=WS_SEND_TIMEOUT)
                return None
            except Exception as e:
                logger.error(f"⚠️ 廣播失敗: {e}")
                return conn

        results = await asyncio.gather(*(_send(c) for c in connections))
        for connection in results:
            if connection is not None:
                self.disconnect(connection)


manager = ConnectionManager()
_photo_announcer = PhotoAnnouncer(manager.broadcast)


# ==================== 應用程式生命週期 ====================

async def _session_cleanup_task() -> None:
    """每小時清理一次過期 session 與速率限制紀錄，防止記憶體無限成長。"""
    while True:
        await asyncio.sleep(3600)
        removed = auth.cleanup_expired_sessions()
        if removed:
            logger.info(f"✓ 已清理 {removed} 個過期 session")
        now = time.monotonic()
        for log, window in (
            (_code_request_log, PUBLIC_RATE_WINDOW),
            (_template_request_log, PUBLIC_RATE_WINDOW),
            (_login_request_log, LOGIN_RATE_WINDOW),
            (_selfie_request_log, SELFIE_RATE_WINDOW),
        ):
            for ip in [ip for ip, times in log.items() if not any(t > now - window for t in times)]:
                del log[ip]
        _cleanup_pickup_records(now)
        _cleanup_scan_records(now)
        auth.cleanup_failed_logins()
        _backup_jobs.expire()


_perf_history: "deque[Dict[str, Any]]" = deque(maxlen=PERF_HISTORY_SIZE)


async def _backup_housekeeping_task() -> None:
    """定期刪除逾時未下載的備份與逾時未完成的待還原備份（不必等管理員開啟後台）。"""
    while True:
        await asyncio.sleep(BACKUP_HOUSEKEEPING_INTERVAL_SECONDS)
        try:
            _backup_jobs.expire()
            _restore_jobs.expire()
        except Exception:  # noqa: BLE001 — 清除失敗不可讓背景工作停止
            logger.exception("✗ 備份暫存檔清除失敗")


async def _system_settings_watch_task() -> None:
    """設定檔被外部修改時（例如透過 SSH 執行 python -m app.settings_cli）自動套用，不需重新啟動。"""
    while True:
        await asyncio.sleep(SYSTEM_SETTINGS_RELOAD_INTERVAL_SECONDS)
        try:
            if _runtime_settings.reload_if_changed():
                _apply_runtime_settings()
                logger.warning("系統參數設定檔已在伺服器上被修改，已重新載入")
        except Exception:  # noqa: BLE001 — 讀取失敗不可讓背景工作停止
            logger.exception("✗ 系統參數設定檔重新載入失敗")


def _process_rss_mb() -> Optional[float]:
    try:
        import psutil
        return round(psutil.Process().memory_info().rss / 1048576, 1)
    except ImportError:
        pass
    try:
        with open("/proc/self/statm") as f:
            return round(int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576, 1)
    except (OSError, ValueError, AttributeError):
        return None


async def _perf_sampler_task() -> None:
    """定期取樣 CPU / 記憶體 / 事件迴圈延遲，供後台效能面板顯示。"""
    last_cpu, last_wall = time.process_time(), time.monotonic()
    while True:
        await asyncio.sleep(PERF_SAMPLE_INTERVAL)
        now_cpu, now_wall = time.process_time(), time.monotonic()
        elapsed = max(now_wall - last_wall, 1e-6)
        _perf_history.append({
            "ts": time.time(),
            "cpu": round((now_cpu - last_cpu) / elapsed * 100, 1),
            "rss_mb": _process_rss_mb(),
            "loop_lag_ms": round(max(elapsed - PERF_SAMPLE_INTERVAL, 0) * 1000, 1),
            "ws": len(manager.active_connections),
            "threads": threading.active_count(),
            "thumb_inflight": len(_thumb_inflight),
        })
        last_cpu, last_wall = now_cpu, now_wall


def _validate_production_config() -> None:
    if not PRODUCTION_MODE:
        return
    parsed = urlsplit(PUBLIC_BASE_URL)
    if (
        not SECURE_COOKIES
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or any(character.isspace() for character in parsed.netloc)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("正式環境需要 SECURE_COOKIES=true 與有效的 HTTPS PUBLIC_BASE_URL")
    try:
        parsed.port
        workers = int(os.getenv("WEB_CONCURRENCY", "1"))
    except ValueError as exc:
        raise RuntimeError("正式環境 URL 的埠號或 WEB_CONCURRENCY 無效") from exc
    if workers != 1:
        raise RuntimeError("正式環境只支援單一 worker")


def _start_watcher(loop: asyncio.AbstractEventLoop) -> None:
    app.state.observer = start_watcher(
        INCOMING_DIR, _photo_announcer.announce, loop, code_assigner=_assign_code, on_ready=_schedule_prewarm,
    )


def _stop_watcher_sync() -> None:
    observer = getattr(app.state, "observer", None)
    app.state.observer = None
    if observer:
        observer.stop()
        observer.join()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _validate_production_config()
    auth.init(ACCOUNTS_FILE)
    try:
        _backup_jobs.reset_work_dir()
    except (OSError, ValueError) as exc:
        if PRODUCTION_MODE:
            raise RuntimeError(f"備份工作目錄設定錯誤：{exc}") from exc
        logger.warning(f"⚠ 備份工作目錄無法使用：{exc}")
    if problem := restore_location_problem(STORAGE_DIR):
        logger.warning(f"⚠ {problem}")
    _sync_wm_font_cache()
    _load_photo_codes()
    _assign_codes_for_existing_incoming()
    line_cfg = _load_line_config()
    if line_cfg:
        _init_line_bot(line_cfg)
    loop = asyncio.get_running_loop()
    _start_watcher(loop)
    app.state.cleanup_task = loop.create_task(_session_cleanup_task())
    app.state.perf_task = loop.create_task(_perf_sampler_task())
    app.state.backup_housekeeping_task = loop.create_task(_backup_housekeeping_task())
    app.state.settings_watch_task = loop.create_task(_system_settings_watch_task())
    logger.info("✓ 拍貼機服務啟動完成")
    yield
    app.state.cleanup_task.cancel()
    app.state.perf_task.cancel()
    app.state.backup_housekeeping_task.cancel()
    app.state.settings_watch_task.cancel()
    if getattr(app.state, "observer", None):
        _stop_watcher_sync()
        logger.info("🛑 資料夾監聽服務已安全關閉")
    if ngrok_is_active():
        stop_tunnel()
    if cloudflared_manager.is_running():
        cloudflared_manager.stop()


# ==================== FastAPI 初始化 ====================

app = FastAPI(
    title=APP_TITLE,
    version=APP_VERSION,
    description=APP_DESCRIPTION,
    docs_url="/api/docs" if ENABLE_API_DOCS else None,
    redoc_url="/api/redoc" if ENABLE_API_DOCS else None,
    openapi_url="/api/openapi.json" if ENABLE_API_DOCS else None,
    lifespan=lifespan,
)

app.add_middleware(
    RequestBodyLimitMiddleware,
    default_limit=DEFAULT_REQUEST_BODY_LIMIT_BYTES,
    route_limits={
        ("POST", f"{API_ADMIN_PREFIX}/upload-bg"): MAX_STANDARD_UPLOAD_REQUEST_BYTES,
        ("POST", ADMIN_FAVICON_ROUTE): MAX_FAVICON_REQUEST_BYTES,
        ("POST", f"{API_ADMIN_PREFIX}/upload-incoming"): MAX_STANDARD_UPLOAD_REQUEST_BYTES,
        ("POST", f"{API_ADMIN_PREFIX}/fonts"): MAX_FONT_BATCH_REQUEST_BYTES,
        ("POST", f"{API_ADMIN_PREFIX}/templates"): MAX_TEMPLATE_REQUEST_BYTES,
        ("POST", f"{API_ADMIN_PREFIX}/templates/replace-image"): MAX_TEMPLATE_REQUEST_BYTES,
        ("POST", f"{API_CUSTOMER_PREFIX}/composite"): MAX_COMPOSITE_REQUEST_BYTES,
        ("POST", API_ADMIN_RESTORE_UPLOAD_ROUTE): BACKUP_RESTORE_MAX_UPLOAD_BYTES,
    },
)

class RuntimeCORSMiddleware(CORSMiddleware):
    """允許的跨來源以後台系統參數為準，儲存後立即生效（環境變數 CORS_ORIGINS 仍優先）。"""

    def is_allowed_origin(self, origin: str) -> bool:
        if self.allow_all_origins:
            return True
        return origin.lower() in _setting("cors_origins")


app.add_middleware(
    RuntimeCORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=CORS_ALLOW_CREDENTIALS,
    allow_methods=CORS_ALLOW_METHODS,
    allow_headers=CORS_ALLOW_HEADERS,
)


def _backup_guard_applies(request: Request) -> bool:
    path = request.url.path
    return (
        request.method in ("POST", "PUT", "PATCH", "DELETE")
        and path.startswith(API_ADMIN_PREFIX + "/")
        and not any(path.startswith(prefix) for prefix in BACKUP_GUARD_EXEMPT_PREFIXES)
    )


@app.middleware("http")
async def backup_running_guard(request: Request, call_next):
    """備份建立中時，會改動 storage 的管理操作先回 409 警告；管理員確認後取消備份再執行。"""
    if _backup_guard_applies(request) and _backup_jobs.is_running():
        username = auth.validate_session(request.cookies.get(SESSION_COOKIE_NAME), touch=False)
        if username:  # 未登入的請求交給路由回 401，不透露也不能取消備份
            if request.headers.get(BACKUP_CANCEL_CONFIRM_HEADER) == "1":
                job = _backup_jobs.cancel_running()
                if job:
                    logger.warning(f"⚠ {username} 確認執行 {request.method} {request.url.path}，已取消建立中的備份")
            else:
                return JSONResponse(
                    {"detail": "備份正在建立中，執行此操作會停止備份", "backup_running": True},
                    status_code=409,
                )
    return await call_next(request)


@app.middleware("http")
async def restore_maintenance_gate(request: Request, call_next):
    """還原備份期間擋下其他請求，並記錄進行中的請求數供還原前等待。"""
    global _inflight_requests
    path = request.url.path
    if path in (API_ADMIN_RESTORE_STATUS_ROUTE, HEALTH_LIVE_ROUTE):
        return await call_next(request)
    if _maintenance_active:
        if request.method == "GET" and not path.startswith("/api/"):
            return HTMLResponse(
                MAINTENANCE_PAGE_HTML,
                status_code=503,
                headers={"Retry-After": str(BACKUP_RESTORE_RETRY_AFTER_SECONDS)},
            )
        return JSONResponse(
            {"detail": "系統正在還原備份，請稍後再試", "maintenance": True},
            status_code=503,
            headers={"Retry-After": str(BACKUP_RESTORE_RETRY_AFTER_SECONDS)},
        )
    _inflight_requests += 1
    try:
        return await call_next(request)
    finally:
        _inflight_requests -= 1


@app.middleware("http")
async def protect_admin_requests(request: Request, call_next):
    path = request.url.path
    if _is_admin_path(path):
        if not _admin_ip_allowed(request):
            return JSONResponse({"detail": "管理端來源不允許"}, status_code=403)
        if not _origin_allowed(request):
            return JSONResponse({"detail": "不允許的來源"}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            expected = _csrf_token(request)
            supplied = request.headers.get(CSRF_HEADER_NAME, "")
            if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
                return JSONResponse({"detail": "CSRF 驗證失敗"}, status_code=403)
    return await call_next(request)


_COMPOSITE_ROUTE = f"{API_CUSTOMER_PREFIX}/composite"


@app.middleware("http")
async def gate_customer_composite(request: Request, call_next):
    """自拍合成的開放、速率與磁碟空間檢查必須在讀取上傳內容之前完成。

    FastAPI 會先把整個 multipart（最多約 145 MB）收進暫存檔才執行路由函式，
    放在路由裡檢查時，關閉自拍或超過速率限制的請求仍會先佔用頻寬與磁碟。
    """
    if request.method == "POST" and request.url.path == _COMPOSITE_ROUTE:
        if not _load_selfie_config()["enabled"]:
            return JSONResponse({"detail": "自拍活動尚未開放"}, status_code=403)
        if not _check_selfie_rate_limit(_get_client_ip(request)):
            return JSONResponse({"detail": "請求過於頻繁，請稍後再試"}, status_code=429)
        try:
            free = shutil.disk_usage(INCOMING_DIR).free
        except OSError:
            free = 0
        if free < _setting("min_free_storage_bytes"):
            logger.warning("儲存空間不足，暫停受理自拍合成（剩餘 %s bytes）", free)
            return JSONResponse({"detail": "系統儲存空間不足，請通知現場人員"}, status_code=503)
    return await call_next(request)


@app.middleware("http")
async def protect_static_incoming(request: Request, call_next):
    """封鎖未授權的原始照片直接存取（繞過取件碼機制的後門）。
    公開縮圖（含浮水印）走 /api/gallery/thumb/；原始檔必須通過 /api/photo/{code} 或管理員 session。
    此 middleware 後定義，執行順序優先於 add_security_headers。
    """
    if request.url.path.startswith(STATIC_INCOMING_ROUTE + "/"):
        pb_session = request.cookies.get(SESSION_COOKIE_NAME)
        if not auth.validate_session(pb_session):
            return Response(
                status_code=401,
                content="需要管理員登入才能直接存取原始照片。請透過取件碼頁面 /download/{code} 取件。",
                media_type="text/plain; charset=utf-8",
                headers={"X-Content-Type-Options": "nosniff"},
            )
    return await call_next(request)


@app.middleware("http")
async def detect_scan_probes(request: Request, call_next):
    _warn_if_forwarded_ip_ignored(request)
    ip = _rate_limit_key(_get_client_ip(request))
    now = time.monotonic()
    if _scan_is_blocked(ip, now):
        return _scan_block_response(ip, now)

    path = _normalize_scan_path(request.url.path)
    if _is_sensitive_scan_path(path) or _is_nested_sensitive_scan_path(path, request):
        if _record_scan_probe(ip, path, now):
            return _scan_block_response(ip, now)
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    # Mounted applications may update root_path in the shared scope.
    original_scope = request.scope.copy()
    response = await call_next(request)
    ignored = any(path == prefix or path.startswith(prefix + "/") for prefix in SCAN_IGNORED_404_PREFIXES)
    if response.status_code == 404 and not ignored:
        if all(route.matches(original_scope)[0] == Match.NONE for route in request.app.router.routes):
            now = time.monotonic()
            if _record_scan_probe(ip, path, now):
                return _scan_block_response(ip, now)
    return response


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = nonce
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Robots-Tag"] = X_ROBOTS_TAG
    # 只有客戶自拍頁需要相機權限；其餘路徑維持全面禁用
    camera_policy = "camera=(self)" if request.url.path == SELFIE_PAGE_ROUTE else "camera=()"
    response.headers["Permissions-Policy"] = f"{camera_policy}, microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; "
        f"style-src 'self' 'nonce-{nonce}' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self'"
    )
    if SECURE_COOKIES:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

@app.middleware("http")
async def private_no_store(request: Request, call_next):
    """後台頁面與管理/登入 API 含個資與一次性 nonce：沒有自訂快取規則的回應一律 no-store。"""
    response = await call_next(request)
    path = request.url.path
    if "cache-control" not in response.headers and (
        path in ADMIN_PAGE_ROUTES
        or any(path == prefix or path.startswith(prefix + "/") for prefix in PRIVATE_NO_STORE_PREFIXES)
    ):
        response.headers["Cache-Control"] = "no-store"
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
    if (method, route_path) in AUDIT_SKIP_ROUTES or status in AUDIT_SKIP_STATUS:
        return False
    if method == "GET" and route_path not in AUDIT_GET_ROUTES:
        return False  # 一般檢視不記錄，只記下載備份、金鑰與日誌
    if route_path == AUDIT_LOGIN_ROUTE and method == "POST":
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
    key = f"{_rate_limit_key(ip)}|{status}"
    for stale in [k for k, at in _audit_blocked_logins.items() if now - at >= AUDIT_BLOCKED_LOGIN_INTERVAL_SECONDS]:
        del _audit_blocked_logins[stale]
    if key in _audit_blocked_logins:
        return True
    _audit_blocked_logins[key] = now
    return False


@app.middleware("http")
async def audit_admin_actions(request: Request, call_next):
    """把後台會改變狀態的操作（與下載備份、日誌等）寫進操作紀錄。

    放在 CSRF、IP 白名單、備份保護、維護模式等 middleware 外層，已登入者被這些檢查擋下也會留下紀錄。
    不記錄 request body（可能含密碼），只記路由、路徑參數與路由以 _audit_note() 補充的說明。
    """
    path = request.url.path
    method = request.method
    if not path.startswith(AUDIT_PATH_PREFIXES) or method in ("HEAD", "OPTIONS"):
        return await call_next(request)
    # 先記下操作者：登出、改密碼、還原後 Session 會失效
    actor = auth.validate_session(request.cookies.get(SESSION_COOKIE_NAME), touch=False) or ""
    has_session = bool(actor)
    note: Dict[str, Any] = {}
    token = _audit_ctx.set(note)
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        _audit_ctx.reset(token)
        route_path, path_params = _audit_route_path(request)
        actor = note.get("actor") or actor
        ip = _get_client_ip(request)
        if (
            _audit_should_record(method, route_path, status, bool(actor))
            and (has_session or not _audit_login_repeat(ip, status))
        ):
            detail = {key: str(value) for key, value in path_params.items()}
            detail.update(note.get("detail") or {})
            _audit_log.record(
                actor=actor or "(未登入)", ip=ip, method=method, path=path,
                route=route_path,
                action=AUDIT_ACTION_LABELS.get((method, route_path), f"{method} {route_path}"),
                status=status, detail=detail,
            )
            if _audit_log.error:
                logger.warning("⚠ %s", _audit_log.error)


# 最外層：壓縮 HTML / JSON 等文字回應（admin.html 約 260 KB）；圖片、備份等已壓縮內容略過
app.add_middleware(
    GZipMiddleware,
    minimum_size=GZIP_MINIMUM_SIZE,
    exclude_content_types=GZIP_EXCLUDED_CONTENT_TYPES,
)


class _CachedStaticFiles(StaticFiles):
    def __init__(self, *args, cache_control: str = STATIC_CACHE_CONTROL, **kwargs):
        super().__init__(*args, **kwargs)
        self.cache_control = cache_control

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code in (200, 304):
            resp.headers["Cache-Control"] = self.cache_control
        return resp


# 原始照片只給已登入的管理員：只能存在該瀏覽器的私人快取，每次使用前以 ETag 確認（未變更回 304）
app.mount(
    STATIC_INCOMING_ROUTE,
    _CachedStaticFiles(directory=str(INCOMING_DIR), cache_control=INCOMING_CACHE_CONTROL),
    name="incoming_photos",
)

app.mount(STATIC_BG_ROUTE, _CachedStaticFiles(directory=str(BG_DIR), cache_control=BG_CACHE_CONTROL), name="bg")
app.mount(STATIC_FONTS_ROUTE, _CachedStaticFiles(directory=str(FONTS_DIR)), name="fonts")


# ==================== Pydantic 模型 ====================

class NgrokStartRequest(BaseModel):
    port: Optional[int] = None

class LoginRequest(BaseModel):
    username: str
    password: str

class AddAccountRequest(BaseModel):
    username: str
    password: str

class ChangePasswordRequest(BaseModel):
    new_password: str
    # 操作者自己目前的密碼（改自己或 admin 重設他人密碼都需要），防止被盜用的 session 直接換掉密碼
    current_password: str = Field(min_length=1, max_length=BACKUP_PASSWORD_MAX_LENGTH)

class SystemSettingsUpdateRequest(BaseModel):
    # 值保留原始 JSON 型別，由 RuntimeSettings 嚴格驗證（不接受 "10" 或 true 當作整數）；null 代表恢復預設
    values: Dict[str, Any]
    # 變更 IP 白名單、信任來源或 CORS 時必填
    password: Optional[str] = Field(default=None, max_length=BACKUP_PASSWORD_MAX_LENGTH)

class LineConfigRequest(BaseModel):
    channel_secret: str
    channel_access_token: str

class IndexTextRequest(BaseModel):
    main_title: str
    subtitle: str
    middle_text: str
    font: str
    # 舊版後台沒有這個欄位時，沿用目前已儲存的設定
    snow_effect: Optional[Literal["auto", "on", "off"]] = None


class GallerySettingsRequest(BaseModel):
    enabled: bool
    watermark_text: str


class AnnouncementSettingsRequest(BaseModel):
    enabled: bool
    content: str = Field(max_length=MAX_ANNOUNCEMENT_TEXT_LENGTH)


class BackupCreateRequest(BaseModel):
    password: str = Field(min_length=1, max_length=BACKUP_PASSWORD_MAX_LENGTH)
    include_sensitive: bool = False


class PasswordConfirmRequest(BaseModel):
    password: str = Field(min_length=1, max_length=BACKUP_PASSWORD_MAX_LENGTH)


class BackupKeyFileRequest(BaseModel):
    content: str = Field(min_length=1, max_length=BACKUP_KEY_FILE_MAX_BYTES)


class SelfieSettingsRequest(BaseModel):
    enabled: bool


class SlotItem(BaseModel):
    slot_id: int
    x: int
    y: int
    width: int
    height: int
    # under：照片墊在模板下方（從透明處露出）；over：照片蓋在模板上方
    layer: Optional[Literal["under", "over"]] = None
    # 第幾張照片（拍攝順序，從 1 起算）；同一個數字的槽位共用同一張照片
    photo: Optional[int] = None


class TemplateSlotsRequest(BaseModel):
    slots: List[SlotItem]
    mirror_rows: Optional[bool] = None


class TemplateUpdateRequest(BaseModel):
    name: Optional[str] = None
    slots: Optional[List[SlotItem]] = None
    mirror_rows: Optional[bool] = None


# ==================== 輔助函數 ====================

def validate_filename_safety(filename: str) -> bool:
    if not filename or filename in ('.', '..'):
        return False
    return not any(p in filename for p in ('/', '\\', '..', '~', '\x00'))


async def _read_upload_limited(file: UploadFile, max_bytes: int, detail: str) -> bytes:
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail=detail)
    return content


def _require_auth(pb_session: Optional[str]) -> str:
    username = auth.validate_session(pb_session)
    if not username:
        raise HTTPException(status_code=401, detail="請先登入")
    return username


_html_cache: Dict[str, Optional[str]] = {}


def _apply_nonce(html: str, nonce: str) -> str:
    return html.replace("__CSP_NONCE__", nonce)


def _get_html(name: str) -> str:
    reload_mode = os.getenv("RELOAD_ADMIN_HTML", "false").lower() == "true"
    if _html_cache.get(name) is None or reload_mode:
        path = Path(TEMPLATE_DIR) / name
        if not path.exists():
            raise FileNotFoundError(f"找不到網頁檔案: {path}")
        _html_cache[name] = path.read_text(encoding="utf-8")
    return _html_cache[name]


def _with_public_theme(html: str) -> str:
    """插入前台共用的深淺色模式片段（須在 _apply_nonce 之前呼叫，片段內的 nonce 佔位符才會被替換）。"""
    return html.replace(PUBLIC_THEME_PLACEHOLDER, _get_html(PUBLIC_THEME_PARTIAL), 1)


# ==================== 頁面路由 ====================

@app.get(ROBOTS_TXT_ROUTE, response_class=PlainTextResponse, include_in_schema=False)
async def get_robots_txt() -> PlainTextResponse:
    """告訴守規矩的爬蟲整站都不要抓；不守規矩的交給掃描偵測或 ngrok 擋爬蟲範本。"""
    return PlainTextResponse(ROBOTS_TXT_BODY, headers={"Cache-Control": "public, max-age=86400"})


@app.get(FAVICON_ROUTE, response_class=Response, status_code=204, include_in_schema=False)
async def get_favicon(request: Request) -> Response:
    if not FAVICON_FILE.is_file():
        return Response(status_code=204, headers={"Cache-Control": "no-cache"})
    try:
        return _cached_file_response(FAVICON_FILE, request, FAVICON_MEDIA_TYPE, "no-cache", vary=None)
    except FileNotFoundError:
        return Response(status_code=204, headers={"Cache-Control": "no-cache"})


def _file_version(path: Path) -> Optional[str]:
    """檔案版本（修改時間 + 大小）：網址只在檔案換掉時改變，平常可直接用瀏覽器快取。"""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


@app.get("/", response_class=HTMLResponse, tags=["Pages"])
async def get_index(request: Request) -> str:
    try:
        return _apply_nonce(_get_html("index.html"), request.state.csp_nonce)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")



@app.get(SELFIE_PAGE_ROUTE, response_class=HTMLResponse, tags=["Pages"])
async def get_selfie_page(request: Request) -> str:
    html = _with_public_theme(_get_html("app.html")).replace(
        "__QR_CODE_GENERATOR__", _get_html("vendor/qrcode-generator-1.4.4.js")
    )
    return _apply_nonce(html, request.state.csp_nonce)


@app.get("/login", response_class=HTMLResponse, tags=["Pages"])
async def get_login_page(
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    if auth.validate_session(pb_session):
        return RedirectResponse(url="/admin", status_code=302)
    try:
        return HTMLResponse(_apply_nonce(_get_html("login.html"), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


@app.get("/admin", response_class=HTMLResponse, tags=["Pages"])
async def get_admin_page(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Response:
    if not auth.validate_session(pb_session):
        return RedirectResponse(url="/login", status_code=302)
    try:
        return HTMLResponse(_apply_nonce(_get_html("admin.html"), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


# ==================== WebSocket 端點 ====================

@app.websocket(WS_PHOTO_ROUTE)
async def websocket_endpoint(websocket: WebSocket) -> None:
    if not _admin_ip_allowed(websocket) or not _origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    if _maintenance_active:
        await websocket.close(code=WS_CLOSE_TRY_AGAIN_LATER)
        return
    pb_session = websocket.cookies.get(SESSION_COOKIE_NAME)
    username = auth.validate_session(pb_session, touch=False)
    if not username:
        await websocket.close(code=1008)  # Policy Violation
        return
    await manager.connect(websocket, username, pb_session)
    try:
        while True:
            remaining = auth.session_remaining_seconds(pb_session)
            if remaining <= 0:
                await manager.disconnect_session(pb_session)
                break
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=remaining)
            except asyncio.TimeoutError:
                continue
    except (WebSocketDisconnect, ConnectionClosedError):
        pass
    except Exception as e:
        logger.error(f"❌ WebSocket 處理失敗: {e}")
    finally:
        manager.disconnect(websocket)


# ==================== 系統端點 ====================

@app.get("/api", tags=["System"])
async def read_root() -> Dict[str, Any]:
    return {
        "status": "online",
        "message": "拍貼機後端核心正在運作中",
        "version": APP_VERSION,
        "timestamp": datetime.now().isoformat(),
    }


@app.get(HEALTH_LIVE_ROUTE, tags=["System"], include_in_schema=False)
async def health_live() -> Dict[str, str]:
    return {"status": "live"}


@app.get("/health/ready", tags=["System"], include_in_schema=False)
async def health_ready() -> JSONResponse:
    storage_writable = False
    storage_free_bytes = 0
    try:
        usage = shutil.disk_usage(STORAGE_DIR)
        storage_free_bytes = usage.free
        with tempfile.NamedTemporaryFile(dir=STORAGE_DIR, prefix=".ready-", delete=True):
            pass
        storage_writable = True
    except OSError:
        logger.exception("Readiness check could not access application storage")

    observer = getattr(app.state, "observer", None)
    watcher_running = bool(observer and observer.is_alive())
    cleanup_task = getattr(app.state, "cleanup_task", None)
    perf_task = getattr(app.state, "perf_task", None)
    background_tasks_running = bool(
        cleanup_task and perf_task and not cleanup_task.done() and not perf_task.done()
    )
    checks = {
        "storage_writable": storage_writable,
        "storage_space": storage_free_bytes >= _setting("min_free_storage_bytes"),
        "watcher_running": watcher_running,
        "background_tasks_running": background_tasks_running,
    }
    is_ready = all(checks.values())
    return JSONResponse(
        {
            "status": "ready" if is_ready else "not_ready",
            "checks": checks,
            "storage_free_bytes": storage_free_bytes,
        },
        status_code=200 if is_ready else 503,
    )


# ==================== 公開 API ====================


@app.get("/api/ngrok-url", tags=["Public"], summary="取得 ngrok 公開網址（公開）")
async def get_ngrok_url_public() -> Dict[str, Any]:
    # 名稱沿用舊版；Cloudflare Tunnel 執行中時回傳它的網址
    return {"public_url": _active_tunnel_url()}


# ==================== Auth API ====================

@app.get("/api/auth/csrf", tags=["Auth"], include_in_schema=False)
async def csrf_token(request: Request, response: Response) -> Dict[str, str]:
    token = _csrf_token(request)
    if token is None:
        cookie = secrets.token_urlsafe(CSRF_TOKEN_BYTES)
        response.set_cookie(
            CSRF_COOKIE_NAME, cookie, httponly=True, secure=SECURE_COOKIES,
            samesite="strict", max_age=SESSION_COOKIE_MAX_AGE_SECONDS,
        )
        token = hmac.new(_csrf_key, f"anonymous:{cookie}".encode(), hashlib.sha256).hexdigest()
    response.headers["Cache-Control"] = "no-store"
    return {"token": token}


@app.post("/api/auth/login", tags=["Auth"], summary="管理員登入")
async def login(body: LoginRequest, http_request: Request, response: Response) -> Dict[str, str]:
    client_ip = _get_client_ip(http_request)
    _audit_note(actor=body.username)
    if not _check_login_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="登入嘗試次數過多，請稍後再試")
    # 失敗鎖定以「帳號＋來源 IP」計算：別人猜錯 admin 密碼只會鎖住他自己的來源
    scope = f"ip:{_rate_limit_key(client_ip)}"
    if auth.is_account_locked(body.username, scope):
        raise HTTPException(status_code=429, detail="登入嘗試次數過多，請稍後再試")
    loop = asyncio.get_running_loop()
    # PBKDF2 為 CPU 密集，不可在事件迴圈內直接執行
    if not await loop.run_in_executor(None, auth.verify_credentials, body.username, body.password, scope):
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
    token = auth.create_session(body.username)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=SECURE_COOKIES,
        samesite="lax",
        max_age=SESSION_COOKIE_MAX_AGE_SECONDS,
    )
    return {"message": "登入成功", "username": body.username}


@app.post("/api/auth/logout", tags=["Auth"], summary="管理員登出")
async def logout(response: Response, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    if pb_session:
        auth.destroy_session(pb_session)
        await manager.disconnect_session(pb_session)
    response.delete_cookie(key=SESSION_COOKIE_NAME)
    # 共用電腦上登出後，瀏覽器快取裡的照片縮圖也一併清掉（僅 HTTPS / localhost 生效）
    response.headers["Clear-Site-Data"] = '"cache"'
    response.headers["Cache-Control"] = "no-store"
    return {"message": "已登出"}


@app.get("/api/auth/me", tags=["Auth"], summary="取得目前登入帳號")
async def get_me(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    # 後台斷線重連時會在背景反覆查詢登入是否仍有效，不能因此延長閒置期限
    username = auth.validate_session(pb_session, touch=False)
    if not username:
        raise HTTPException(status_code=401, detail="尚未登入")
    return {"username": username}


# ==================== 帳號管理 API ====================

@app.get(f"{API_ADMIN_PREFIX}/accounts", tags=["Accounts"])
async def list_accounts(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_auth(pb_session)
    return {
        "accounts": auth.get_accounts(),
        "current": username,
        "super_admin": SUPER_ADMIN_USERNAME,
    }


@app.post(f"{API_ADMIN_PREFIX}/accounts", tags=["Accounts"])
async def add_account(request: AddAccountRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    # 只有 admin 能新增帳號：一般帳號被盜用時，不能藉此建立後門帳號
    _require_super_admin(pb_session, "僅 admin 可新增帳號")
    ok, msg = auth.add_account(request.username, request.password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.put(f"{API_ADMIN_PREFIX}/accounts/{{username}}/password", tags=["Accounts"])
async def change_password(username: str, request: ChangePasswordRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    operator = _require_auth(pb_session)
    if operator != SUPER_ADMIN_USERNAME and operator != username:
        raise HTTPException(status_code=403, detail="只能修改自己的密碼")
    await _confirm_password(operator, request.current_password)
    ok, msg = auth.change_password(username, request.new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await manager.disconnect_user(username)
    return {"message": msg}


@app.delete(f"{API_ADMIN_PREFIX}/accounts/{{username}}", tags=["Accounts"])
async def delete_account(username: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    operator = _require_auth(pb_session)
    if operator != SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="僅 admin 可刪除帳號")
    if username == SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="無法刪除最高管理者帳號")
    ok, msg = auth.delete_account(username)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await manager.disconnect_user(username)
    return {"message": msg}


# ==================== 底圖管理 API ====================

def _validate_favicon(content: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(content)) as icon:
            if icon.format != "ICO":
                return False
            sizes = icon.ico.sizes()
            if not sizes or any(
                width > MAX_FAVICON_DIMENSION or height > MAX_FAVICON_DIMENSION
                for width, height in sizes
            ):
                return False
            for size in sizes:
                icon.ico.getimage(size).load()
            return True
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, OSError, SyntaxError, ValueError):
        return False


@app.post(ADMIN_FAVICON_ROUTE, tags=["Favicon"])
async def upload_favicon(
    file: UploadFile = File(...),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    _require_auth(pb_session)
    if not file.filename:
        raise HTTPException(status_code=400, detail="請選擇檔案")
    if Path(file.filename).suffix.lower() != ".ico":
        raise HTTPException(status_code=400, detail="僅支援 ICO 格式")
    content = await _read_upload_limited(
        file, MAX_FAVICON_SIZE_BYTES, "檔案超過 1MB 限制"
    )
    loop = asyncio.get_running_loop()
    if not await loop.run_in_executor(None, _validate_favicon, content):
        raise HTTPException(status_code=400, detail="無效的 ICO 圖示檔案")
    atomic_write_bytes(FAVICON_FILE, content)
    return {"message": "網站圖示已更新"}


@app.delete(ADMIN_FAVICON_ROUTE, tags=["Favicon"])
async def delete_favicon(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_auth(pb_session)
    try:
        FAVICON_FILE.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="尚未上傳網站圖示")
    return {"message": "網站圖示已移除"}


@app.get(ADMIN_FAVICON_STATUS_ROUTE, tags=["Favicon"])
async def get_favicon_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    version = _file_version(FAVICON_FILE)
    return {"exists": version is not None, "version": version}


def _process_bg_image(content: bytes) -> tuple[int, int]:
    img = Image.open(io.BytesIO(content)).convert("RGB")
    if img.width > 1920:
        ratio = 1920 / img.width
        img = img.resize((1920, int(img.height * ratio)), Image.LANCZOS)
    img.save(str(BG_DIR / "bg.jpg"), "JPEG", quality=82, optimize=True, progressive=True)
    img.save(str(BG_DIR / "bg.webp"), "WEBP", quality=78, method=6)
    return img.width, img.height


@app.post(f"{API_ADMIN_PREFIX}/upload-bg", tags=["Background"])
async def upload_bg(file: UploadFile = File(...), pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_auth(pb_session)
    if not file.filename:
        raise HTTPException(status_code=400, detail="請選擇檔案")
    ext = Path(file.filename).suffix.lower()
    if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
        raise HTTPException(status_code=400, detail="僅支援 JPG / PNG / WebP 格式")
    content = await _read_upload_limited(file, MAX_FILE_SIZE_BYTES, "檔案超過 50MB 限制")
    try:
        loop = asyncio.get_running_loop()
        w, h = await loop.run_in_executor(None, _process_bg_image, content)
        logger.info(f"✓ 首頁底圖已更新 ({w}×{h})")
        return {"message": "底圖上傳成功", "url": f"{STATIC_BG_ROUTE}/bg.jpg"}
    except Exception as e:
        logger.error(f"底圖處理失敗: {e}")
        raise HTTPException(status_code=500, detail="圖片處理失敗")


@app.delete(f"{API_ADMIN_PREFIX}/bg", tags=["Background"])
async def delete_bg(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_auth(pb_session)
    bg_path = BG_DIR / "bg.jpg"
    try:
        bg_path.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="尚未上傳底圖")
    (BG_DIR / "bg.webp").unlink(missing_ok=True)
    return {"message": "底圖已刪除"}


@app.get(f"{API_ADMIN_PREFIX}/bg-status", tags=["Background"])
async def get_bg_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    bg_path = BG_DIR / "bg.jpg"
    version = _file_version(bg_path)
    return {
        "exists": version is not None,
        "url": f"{STATIC_BG_ROUTE}/bg.jpg" if version else None,
        "version": version,
    }


# ==================== 首頁文字 API ====================

@app.get("/api/index-text", tags=["IndexText"])
async def get_index_text() -> Dict[str, str]:
    return _load_index_text()


@app.post(f"{API_ADMIN_PREFIX}/index-text", tags=["IndexText"])
async def save_index_text(request: IndexTextRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_auth(pb_session)
    if request.font not in GOOGLE_FONTS:
        custom_families = {f["family"] for f in _load_fonts_meta()}
        if request.font not in custom_families:
            raise HTTPException(status_code=400, detail="字體不存在")
    data = {
        "main_title": request.main_title[:30],
        "subtitle": request.subtitle[:30],
        "middle_text": request.middle_text[:60],
        "font": request.font,
        "snow_effect": request.snow_effect or _load_index_text()["snow_effect"],
    }
    _save_index_text(data)
    return {"message": "首頁文字設定已儲存"}


@app.get(f"{API_ADMIN_PREFIX}/diagnostics", tags=["System"], summary="效能診斷（僅最高管理者）")
async def get_diagnostics(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    if _require_auth(pb_session) != SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="僅 admin 可查看系統效能")

    def _collect() -> Dict[str, Any]:
        thumbs = [f for f in THUMB_DIR.iterdir() if f.is_file()]
        return {
            "thumb_files": len(thumbs),
            "thumb_mb": round(sum(f.stat().st_size for f in thumbs) / 1048576, 1),
            "incoming_files": len(_scan_incoming_names()),
        }

    info = await asyncio.get_running_loop().run_in_executor(None, _collect)
    info.update({
        "ws_connections": len(manager.active_connections),
        "thumb_inflight": len(_thumb_inflight),
        "sessions": len(auth._sessions),
        "sample_interval": PERF_SAMPLE_INTERVAL,
        "history": list(_perf_history),
    })
    usage = await asyncio.get_running_loop().run_in_executor(None, shutil.disk_usage, STORAGE_DIR)
    info["storage_total_bytes"] = usage.total
    info["storage_free_bytes"] = usage.free
    return info


# ==================== 備份 API ====================

def _require_super_admin(pb_session: Optional[str], detail: str) -> str:
    username = _require_auth(pb_session)
    if username != SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail=detail)
    return username


@app.get(f"{API_ADMIN_BACKUP_ROUTE}/status", tags=["Backup"], summary="備份狀態（僅最高管理者）")
async def get_backup_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可建立備份")
    job = _backup_jobs.latest_for(username)
    return {
        "download_ttl_seconds": BACKUP_DOWNLOAD_TTL_SECONDS,
        "job": job.public() if job else None,
    }


@app.post(API_ADMIN_BACKUP_ROUTE, tags=["Backup"], summary="建立加密備份（僅最高管理者）")
async def create_admin_backup(
    body: BackupCreateRequest, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可建立備份")
    # 下載備份等同取得所有照片與設定：再次確認密碼
    await _confirm_password(username, body.password)
    loop = asyncio.get_running_loop()
    if _restore_jobs.is_busy():
        raise HTTPException(status_code=409, detail="正在上傳或還原備份，請稍後再建立")
    try:
        job = _backup_jobs.prepare(username, body.include_sensitive)
    except BackupBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    loop.run_in_executor(None, _backup_jobs.run, job)
    logger.info(f"✓ {username} 開始建立備份（含敏感資料: {body.include_sensitive}）")
    return {"job": job.public()}


@app.get(f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}", tags=["Backup"], summary="查詢備份進度")
async def get_admin_backup_job(job_id: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可建立備份")
    job = _backup_jobs.get(job_id, username)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到備份，可能已下載或逾時")
    return {"job": job.public()}


@app.delete(f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}", tags=["Backup"], summary="取消建立中的備份")
async def cancel_admin_backup(job_id: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可建立備份")
    job = _backup_jobs.get(job_id, username)
    if job is None or _backup_jobs.cancel_running(job_id) is None:
        raise HTTPException(status_code=404, detail="找不到建立中的備份")
    logger.info(f"✓ {username} 取消建立中的備份 {job.filename}")
    return {"job": job.public()}


@app.get(f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download", tags=["Backup"], summary="下載加密備份（一次性）")
async def download_admin_backup(job_id: str, pb_session: Optional[str] = Cookie(default=None)) -> FileResponse:
    username = _require_super_admin(pb_session, "僅 admin 可下載備份")
    job = _backup_jobs.claim_download(job_id, username)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到備份，可能已下載或逾時，請重新建立")
    logger.info(f"✓ {username} 下載備份 {job.filename}")
    return FileResponse(
        str(job.path),
        media_type=BACKUP_MEDIA_TYPE,
        filename=job.filename,
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(_backup_jobs.discard_file, job),
    )


@app.get(f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/key", tags=["Backup"], summary="下載這份備份專屬的金鑰檔")
async def download_admin_backup_key(job_id: str, pb_session: Optional[str] = Cookie(default=None)) -> Response:
    username = _require_super_admin(pb_session, "僅 admin 可下載備份")
    job = _backup_jobs.key_for(job_id, username)
    if job is None or not job.key:
        raise HTTPException(status_code=404, detail="找不到這份備份的金鑰，可能已逾時，請重新建立備份")
    content = build_key_file(job.key, backup_file=job.filename)
    logger.info(f"✓ {username} 下載備份金鑰檔 {job.key_filename}")
    return Response(
        content=content,
        media_type=BACKUP_KEY_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{job.key_filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ==================== 還原 API ====================

async def _confirm_password(username: str, password: Optional[str]) -> None:
    """已登入者執行敏感操作前再次確認密碼。失敗次數獨立計算，不會連帶鎖住登入。"""
    if not password:
        raise HTTPException(status_code=400, detail="請輸入密碼以確認此操作")
    if auth.is_account_locked(username, auth.CONFIRM_SCOPE):
        raise HTTPException(status_code=429, detail="密碼錯誤次數過多，請稍後再試")
    loop = asyncio.get_running_loop()
    # PBKDF2 為 CPU 密集，不可在事件迴圈內直接執行
    if not await loop.run_in_executor(None, auth.verify_credentials, username, password, auth.CONFIRM_SCOPE):
        raise HTTPException(status_code=403, detail="密碼錯誤")


def _ensure_storage_dirs() -> None:
    for directory in (INCOMING_DIR, BG_DIR, THUMB_DIR, FONTS_DIR, TEMPLATES_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def _reload_state_after_restore() -> List[str]:
    """storage 被替換後，重新載入所有記憶體快取與設定；回傳非致命警告。"""
    global _gallery_config_cache, _announcement_config_cache, _selfie_config_cache, _templates_cache
    warnings: List[str] = []
    _ensure_storage_dirs()
    _gallery_config_cache = None
    _announcement_config_cache = None
    _selfie_config_cache = None
    _templates_cache = None
    _log_redactor.invalidate_secrets()
    _gallery_list_cache.clear()
    _photo_announcer.clear()
    try:
        _runtime_settings.load()
        _apply_runtime_settings()
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"系統參數載入失敗: {exc}")
    _photo_codes.clear()
    _code_to_file.clear()
    try:
        _load_photo_codes()
        _assign_codes_for_existing_incoming()
    except RuntimeError as exc:
        warnings.append(str(exc))
    try:
        _sync_wm_font_cache()
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"浮水印快取同步失敗: {exc}")
    try:
        auth.init(ACCOUNTS_FILE)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"帳號資料載入失敗: {exc}")
    # 帳號可能已改變：所有人重新登入
    auth._sessions.clear()
    auth._failed_logins.clear()
    line_bot.reset()
    line_cfg = _load_line_config()
    if line_cfg:
        try:
            _init_line_bot(line_cfg)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"LINE BOT 初始化失敗: {exc}")
    return warnings


def _current_access_settings() -> Dict[str, Any]:
    """還原前的存取限制設定（不含被環境變數鎖定的項目，那些不受設定檔影響）。"""
    return {
        key: _setting(key) for key in SYSTEM_ACCESS_SETTING_KEYS
        if not _runtime_settings.env_locked(key)
    }


def _keep_access_if_restore_locks_out(request: Optional[Request], previous: Dict[str, Any]) -> List[str]:
    """還原的存取限制會把執行還原的管理員擋在後台外時，改回還原前的存取限制（比照儲存時的防呆）。"""
    if request is None or not previous:
        return []
    problem = _access_lockout_problem(request, {key: _setting(key) for key in SYSTEM_ACCESS_SETTING_KEYS})
    if problem is None:
        return []
    try:
        _runtime_settings.update(previous)
    except (SettingsValidationError, OSError) as exc:
        logger.error(f"✗ 還原後無法改回原本的存取限制: {exc}")
        return [
            "備份中的存取限制會擋住你目前的連線，且無法自動改回原本的設定；"
            "若無法進入後台，請在伺服器上執行 python -m app.settings_cli reset-access"
        ]
    logger.warning("⚠ 備份中的存取限制會擋住執行還原的連線，已保留還原前的存取限制")
    return [
        "備份中的存取限制（IP 白名單／信任來源／CORS）會擋住你目前的連線，"
        "因此保留了還原前的存取限制；其他資料已照備份還原，需要時請到「安全 → 存取與來源限制」手動調整"
    ]


async def _reapply_ngrok_after_restore(previous_ngrok: Tuple[Optional[str], Optional[str]]) -> List[str]:
    """執行中的 ngrok 隧道不會自動讀取還原後的設定：Traffic Policy 即時重新套用，網域／Token 改變則提醒重啟。"""
    if not ngrok_is_active():
        return []
    warnings: List[str] = []
    try:
        policy = ngrok_policy.load_policy(NGROK_TRAFFIC_POLICY_FILE)
    except ngrok_policy.PolicyValidationError as exc:
        warnings.append(f"還原後的 ngrok Traffic Policy 有誤，執行中的 ngrok 仍使用還原前的規則：{exc}")
    else:
        try:
            await asyncio.get_running_loop().run_in_executor(None, update_traffic_policy, policy)
        except RuntimeError as exc:
            warnings.append(
                f"無法把還原後的 ngrok Traffic Policy 套用到執行中的 ngrok，請停止後重新啟動 ngrok：{exc}"
            )
    if (_load_ngrok_domain(), _load_ngrok_token()) != previous_ngrok:
        warnings.append("ngrok 網域或 Token 已換成備份中的設定，請停止後重新啟動 ngrok 才會生效")
    return warnings


async def _run_restore(pending, encryption_key: bytes, username: str, request: Optional[Request] = None) -> None:
    global _maintenance_active
    loop = asyncio.get_running_loop()
    result: Dict[str, Any] = {
        "state": "failed",
        "filename": pending.filename,
        "by": username,
        "started_at": time.time(),
        "previous": None,
        "warnings": [],
        "error": None,
    }
    _maintenance_active = True
    logger.warning(f"⚠ {username} 開始還原備份，進入維護模式")
    try:
        await manager.disconnect_all()
        deadline = time.monotonic() + BACKUP_RESTORE_DRAIN_SECONDS
        while _inflight_requests > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        await loop.run_in_executor(None, _stop_watcher_sync)
        pending_thumbs = [future for future in _thumb_inflight.values() if not future.done()]
        if pending_thumbs:
            await asyncio.wait(pending_thumbs, timeout=BACKUP_RESTORE_DRAIN_SECONDS)
        previous_access = _current_access_settings()
        previous_ngrok = (_load_ngrok_domain(), _load_ngrok_token())
        previous_cloudflare = _cloudflare_settings()
        previous = await loop.run_in_executor(None, functools.partial(
            restore_backup, pending.path, STORAGE_DIR,
            encryption_key=encryption_key, require_encrypted=True,
        ))
        result["warnings"] = _reload_state_after_restore()
        result["warnings"] += _keep_access_if_restore_locks_out(request, previous_access)
        result["warnings"] += await _reapply_ngrok_after_restore(previous_ngrok)
        if cloudflared_manager.is_running() and _cloudflare_settings() != previous_cloudflare:
            result["warnings"].append("Cloudflare Tunnel 設定已換成備份中的版本，請停止後重新啟動 Cloudflare Tunnel 才會生效")
        result["previous"] = previous.name if previous else None
        result["state"] = "done"
        logger.warning(f"✓ 備份還原完成，原資料保留於 {result['previous']}")
    except asyncio.CancelledError:
        result["error"] = "還原被中斷（服務正在關閉）"
        raise
    except Exception as exc:  # noqa: BLE001 — 失敗時 storage 維持原狀，錯誤回報後台
        result["error"] = str(exc) if isinstance(exc, (ValueError, OSError)) else "還原失敗"
        logger.exception("✗ 備份還原失敗，storage 維持原狀")
    finally:
        result["finished_at"] = time.time()
        try:
            _ensure_storage_dirs()
            _start_watcher(loop)
        except Exception:  # noqa: BLE001
            logger.exception("✗ 還原後無法重新啟動資料夾監聽")
            result["warnings"].append("資料夾監聽無法重新啟動，請重新啟動服務")
        # 先解除維護模式再公布結果：後台看到「完成」後立即重新整理時不會再碰到維護頁
        _maintenance_active = False
        _restore_jobs.finish(pending, result)


@app.get(API_ADMIN_RESTORE_STATUS_ROUTE, tags=["Backup"], summary="還原狀態（僅最高管理者）")
async def get_restore_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可還原備份")
    pending = _restore_jobs.pending_for(username)
    return {
        "max_upload_bytes": BACKUP_RESTORE_MAX_UPLOAD_BYTES,
        "window_seconds": _setting("backup_restore_window_seconds"),
        "last_expired": _restore_jobs.last_expired,
        "maintenance": _maintenance_active,
        "pending": pending.public() if pending else None,
        "last_result": _restore_jobs.last_result,
    }


async def _stream_request_to_file(request: Request, pending) -> int:
    destination = pending.path
    loop = asyncio.get_running_loop()
    handle = await loop.run_in_executor(None, functools.partial(destination.open, "xb"))
    size = 0
    buffer = bytearray()
    try:
        async for chunk in request.stream():
            _restore_jobs.check_window(pending)
            size += len(chunk)
            if size > BACKUP_RESTORE_MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="備份檔超過上傳大小限制")
            buffer += chunk
            if len(buffer) >= BACKUP_UPLOAD_WRITE_CHUNK_BYTES:
                await loop.run_in_executor(None, handle.write, bytes(buffer))
                buffer.clear()
        if buffer:
            await loop.run_in_executor(None, handle.write, bytes(buffer))
    finally:
        await loop.run_in_executor(None, handle.close)
    return size


@app.post(API_ADMIN_RESTORE_UPLOAD_ROUTE, tags=["Backup"], summary="上傳加密備份並驗證（僅最高管理者）")
async def upload_restore_backup(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可還原備份")
    if _backup_jobs.is_running():
        raise HTTPException(status_code=409, detail="備份建立中，請稍後再上傳")
    if problem := await asyncio.get_running_loop().run_in_executor(None, restore_location_problem, STORAGE_DIR):
        # 先擋下，免得上傳好幾 GB 後才在維護模式中失敗
        raise HTTPException(status_code=409, detail=problem)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit():
        usage = await asyncio.get_running_loop().run_in_executor(None, shutil.disk_usage, BACKUP_WORK_DIR.parent)
        if usage.free < int(declared) + BACKUP_FREE_SPACE_MARGIN_BYTES:
            raise HTTPException(status_code=400, detail="磁碟空間不足，無法上傳備份")
    filename = unquote(request.headers.get(BACKUP_RESTORE_FILENAME_HEADER, "")) or "backup.pbbak"
    try:
        pending = _restore_jobs.begin_upload(username, filename)
    except RestoreBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    try:
        size = await _stream_request_to_file(request, pending)
        if size:
            _restore_jobs.mark_uploaded(pending, size)
    except BaseException as exc:
        _restore_jobs.fail(pending, "上傳未完成")
        if isinstance(exc, RestoreWindowExpiredError):
            raise HTTPException(status_code=408, detail=str(exc))
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, OSError):
            raise HTTPException(status_code=500, detail=f"無法儲存上傳的備份: {exc}")
        raise
    if size == 0:
        _restore_jobs.fail(pending, "上傳的檔案是空的")
        raise HTTPException(status_code=400, detail="上傳的檔案是空的")
    logger.info(f"✓ {username} 上傳備份 {pending.filename}（{size} bytes），等待金鑰檔")
    return {"pending": pending.public()}


@app.post(f"{API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/key", tags=["Backup"], summary="提供金鑰檔並驗證已上傳的備份")
async def verify_restore_with_key(
    pending_id: str, body: BackupKeyFileRequest, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可還原備份")
    try:
        key, _ = parse_key_file(body.content.encode("utf-8"))
    except BackupKeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    pending = _restore_jobs.start_verify(pending_id, username)
    if pending is None:
        _restore_jobs.expire()
        raise HTTPException(status_code=404, detail="找不到等待金鑰的備份（可能已超過上傳時限），請重新上傳")
    asyncio.get_running_loop().run_in_executor(None, _restore_jobs.verify, pending, key)
    logger.info(f"✓ {username} 提供金鑰檔，開始驗證 {pending.filename}")
    return {"pending": pending.public()}


@app.delete(API_ADMIN_RESTORE_UPLOAD_ROUTE, tags=["Backup"], summary="取消待還原的備份")
async def cancel_restore_upload(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可還原備份")
    try:
        removed = _restore_jobs.discard(username)
    except RestoreBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"removed": removed}


@app.post(f"{API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/confirm", tags=["Backup"], summary="確認還原（進入維護模式）")
async def confirm_restore(
    pending_id: str, body: PasswordConfirmRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    global _restore_task
    username = _require_super_admin(pb_session, "僅 admin 可還原備份")
    await _confirm_password(username, body.password)
    if _backup_jobs.is_running() or _maintenance_active:
        raise HTTPException(status_code=409, detail="備份建立或還原進行中，請稍後再試")
    pending = _restore_jobs.claim(pending_id, username)
    if pending is None:
        raise HTTPException(status_code=404, detail="找不到已驗證的備份，請重新上傳")
    _restore_task = asyncio.create_task(_run_restore(pending, pending.key, username, request))
    return {"state": "restoring"}


@app.get(f"{API_ADMIN_RESTORE_ROUTE}/previous", tags=["Backup"], summary="列出還原前保留的資料")
async def list_previous_storage(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可管理還原前資料")
    entries = await asyncio.get_running_loop().run_in_executor(None, list_pre_restore_dirs, STORAGE_DIR)
    return {"entries": entries}


@app.post(f"{API_ADMIN_RESTORE_ROUTE}/previous/{{name}}/delete", tags=["Backup"], summary="永久刪除還原前保留的資料")
async def delete_previous_storage(
    name: str, body: PasswordConfirmRequest, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    username = _require_super_admin(pb_session, "僅 admin 可管理還原前資料")
    await _confirm_password(username, body.password)
    try:
        await asyncio.get_running_loop().run_in_executor(None, delete_pre_restore_dir, name, STORAGE_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    logger.warning(f"⚠ {username} 永久刪除還原前資料 {name}")
    return {"message": "已刪除"}


# ==================== 公開照片集 API ====================

_gallery_list_cache: List[Any] = []  # [monotonic 時間, 檔名列表]；空 list 表示無快取


def _scan_incoming_names() -> List[str]:
    paths = []
    for p in INCOMING_DIR.iterdir():
        if p.suffix.lower() in SUPPORTED_IMAGE_FORMATS:
            try:
                paths.append((p.name, p.stat().st_mtime))
            except (FileNotFoundError, OSError):
                pass
    paths.sort(key=lambda x: x[1], reverse=True)
    return [n for n, _ in paths]


@app.get("/api/gallery", tags=["Public"], summary="公開照片集列表")
async def get_gallery_list() -> Dict[str, Any]:
    gallery_cfg = _load_gallery_config()
    enabled = gallery_cfg.get("enabled", False)
    wm_text = gallery_cfg.get("watermark_text") or GALLERY_CONFIG_DEFAULTS["watermark_text"]
    wm_version = _wm_version(wm_text)
    if not enabled:
        return {"enabled": False, "photos": [], "count": 0, "wm_version": wm_version}
    try:
        now = time.monotonic()
        cached = _gallery_list_cache
        if cached and now - cached[0] < GALLERY_LIST_TTL:
            names = cached[1]
        else:
            names = await asyncio.get_running_loop().run_in_executor(None, _scan_incoming_names)
            _gallery_list_cache[:] = [now, names]
        return {"enabled": True, "photos": list(names), "count": len(names), "wm_version": wm_version}
    except Exception:
        logger.exception("公開 Gallery 列表讀取失敗")
        raise HTTPException(status_code=503, detail="目前無法取得照片列表")


@app.get("/api/gallery/thumb/{filename}", tags=["Public"], summary="公開照片縮圖（含浮水印）")
async def get_gallery_thumb_public(filename: str, request: Request = None) -> Response:
    if not _load_gallery_config().get("enabled", False):
        raise HTTPException(status_code=404, detail="公開照片集未啟用")
    if not validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    src_path = INCOMING_DIR / filename
    if not src_path.exists():
        raise HTTPException(status_code=404, detail="找不到照片")
    try:
        src_path.resolve().relative_to(INCOMING_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="路徑驗證失敗")
    # 以 hash 命名快取，避免中文/特殊字元檔名在不同 OS 的相容問題
    accept = request.headers.get("accept", "") if request else WEBP_MEDIA_TYPE
    fmt = WEBP_FORMAT if WEBP_MEDIA_TYPE in accept else JPEG_FORMAT
    thumb_path = _pub_thumb_path(filename, fmt)
    if not thumb_path.exists():
        try:
            gallery_cfg = _load_gallery_config()
            wm_text = gallery_cfg.get("watermark_text") or GALLERY_CONFIG_DEFAULTS["watermark_text"]
            await _ensure_thumb(
                thumb_path, _generate_public_thumbnail, src_path, thumb_path, wm_text, fmt,
            )
        except Exception as e:
            logger.error(f"公開縮圖生成失敗 {filename}: {e}")
            raise HTTPException(status_code=500, detail="縮圖生成失敗")
    return _cached_file_response(
        thumb_path,
        request,
        WEBP_MEDIA_TYPE if fmt == WEBP_FORMAT else JPEG_MEDIA_TYPE,
        THUMB_CACHE_CONTROL,
    )


# ==================== Gallery 設定 API ====================

@app.get(f"{API_ADMIN_PREFIX}/gallery-settings", tags=["Gallery"])
async def get_gallery_settings(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    return _load_gallery_config()


@app.post(f"{API_ADMIN_PREFIX}/gallery-settings", tags=["Gallery"])
async def update_gallery_settings(
    request: GallerySettingsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    _require_auth(pb_session)
    wm_text = request.watermark_text.strip()[:40] or GALLERY_CONFIG_DEFAULTS["watermark_text"]
    current = _load_gallery_config()
    watermark_changed = current.get("watermark_text") != wm_text
    data = {"enabled": request.enabled, "watermark_text": wm_text}
    _save_gallery_config(data)
    if watermark_changed:
        _invalidate_public_thumbs()
    return {"message": "Gallery 設定已儲存"}


@app.get("/api/announcement", tags=["Public"], summary="公開系統公告")
async def get_announcement() -> Dict[str, Any]:
    config = _load_announcement_config()
    content_html = _render_announcement_markdown(config["content"]) if config["enabled"] else ""
    return {"enabled": config["enabled"], "content_html": content_html}


@app.get(f"{API_ADMIN_PREFIX}/announcement-settings", tags=["System"])
async def get_announcement_settings(
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    _require_auth(pb_session)
    return _load_announcement_config()


@app.post(f"{API_ADMIN_PREFIX}/announcement-settings", tags=["System"])
async def update_announcement_settings(
    request: AnnouncementSettingsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    _require_auth(pb_session)
    data = {"enabled": request.enabled, "content": request.content}
    _save_announcement_config(data)
    return {"message": "系統公告設定已儲存"}


# ==================== 自訂字型 API ====================

@app.get("/api/fonts", tags=["Fonts"])
async def list_fonts_public() -> Dict[str, Any]:
    return {"fonts": _load_fonts_meta()}


@app.post(f"{API_ADMIN_PREFIX}/fonts", tags=["Fonts"])
async def upload_font(files: List[UploadFile] = File(...), pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    if not files:
        raise HTTPException(status_code=400, detail="請選擇字型檔案")
    if len(files) > MAX_FONT_UPLOAD_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"單次最多上傳 {MAX_FONT_UPLOAD_FILES} 個字型檔案",
        )

    uploaded: List[Dict[str, str]] = []
    errors: List[Dict[str, str]] = []
    fonts = _load_fonts_meta()

    for file in files:
        if not file.filename:
            errors.append({"filename": "", "error": "空白檔名"})
            continue
        ext = Path(file.filename).suffix.lower()
        if ext not in SUPPORTED_FONT_EXTS:
            errors.append({"filename": file.filename, "error": "僅支援 TTF / OTF / WOFF / WOFF2 格式"})
            continue
        try:
            content = await _read_upload_limited(file, MAX_FONT_SIZE_BYTES, "字型檔案超過 20MB 限制")
        except HTTPException as exc:
            errors.append({"filename": file.filename, "error": str(exc.detail)})
            continue
        raw_stem = Path(file.filename).stem
        safe_family = re.sub(r"[^\w\s\-]", "", raw_stem).strip() or "CustomFont"
        safe_filename = safe_family + ext
        (FONTS_DIR / safe_filename).write_bytes(content)
        fonts = [f for f in fonts if f["filename"] != safe_filename]
        fonts.append({"family": safe_family, "filename": safe_filename, "format": SUPPORTED_FONT_EXTS[ext]})
        uploaded.append({"family": safe_family, "filename": safe_filename})
        logger.info(f"✓ 自訂字型已上傳: {safe_filename}")

    if uploaded:
        _save_fonts_meta(fonts)

    return {"message": f"上傳完成 ({len(uploaded)}/{len(files)})", "uploaded": uploaded, "errors": errors}


@app.delete(f"{API_ADMIN_PREFIX}/fonts/{{filename}}", tags=["Fonts"])
async def delete_font(filename: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_auth(pb_session)
    if not validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    font_path = FONTS_DIR / filename
    try:
        font_path.resolve().relative_to(FONTS_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="路徑驗證失敗")
    try:
        font_path.unlink()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="找不到字型")
    fonts = [f for f in _load_fonts_meta() if f["filename"] != filename]
    _save_fonts_meta(fonts)
    return {"message": f"已刪除字型 {filename}"}


# ==================== 拍攝照片管理 API ====================

INCOMING_PAGE_SIZE_DEFAULT = 24
INCOMING_PAGE_SIZE_MAX = 200


def _filter_incoming_names(names: List[str], query: str) -> List[str]:
    """依取件碼（忽略大小寫、空白與連字號）或檔名片段篩選。"""
    needle = query.strip().lower()
    if not needle:
        return names
    code_needle = re.sub(r"[\s\-]", "", needle).upper()
    result = []
    for name in names:
        code = _photo_codes.get(name) or ""
        if (code_needle and code_needle in code) or needle in name.lower():
            result.append(name)
    return result


@app.get(f"{API_ADMIN_PREFIX}/incoming", tags=["Incoming"])
async def list_incoming(
    page: int = Query(1, ge=1, le=1_000_000),
    page_size: int = Query(INCOMING_PAGE_SIZE_DEFAULT, ge=1, le=INCOMING_PAGE_SIZE_MAX),
    q: str = Query("", max_length=64),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """分頁列出照片（新到舊）。count = 符合條件的總數，total = 全部照片數。"""
    _require_auth(pb_session)
    try:
        names = await asyncio.get_running_loop().run_in_executor(None, _scan_incoming_names)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"無法取得照片列表: {e}")
    total = len(names)
    matched = _filter_incoming_names(names, q)
    count = len(matched)
    pages = max(1, -(-count // page_size))
    page = min(page, pages)
    start = (page - 1) * page_size
    photos = [{"filename": n, "code": _photo_codes.get(n)} for n in matched[start:start + page_size]]
    return {
        "photos": photos,
        "count": count,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
    }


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


def _cached_file_response(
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


_thumb_semaphore = asyncio.Semaphore(THUMB_MAX_CONCURRENCY)
_thumb_inflight: Dict[Path, "asyncio.Future[None]"] = {}


async def _ensure_thumb(thumb_path: Path, fn, *args) -> None:
    """限制同時生成數，並讓同一縮圖的並發請求共用同一個工作。"""
    if thumb_path.exists():
        return
    fut = _thumb_inflight.get(thumb_path)
    if fut is None:
        async def _job() -> None:
            async with _thumb_semaphore:
                if not thumb_path.exists():
                    await asyncio.get_running_loop().run_in_executor(None, fn, *args)
        fut = asyncio.ensure_future(_job())
        _thumb_inflight[thumb_path] = fut
        fut.add_done_callback(lambda _f: _thumb_inflight.pop(thumb_path, None))
    await asyncio.shield(fut)


# 預先生成一次只跑一個，保留其餘名額給使用者的即時請求
_prewarm_lock = asyncio.Semaphore(1)
_prewarm_tasks: set = set()


async def _prewarm_thumbs(filename: str) -> None:
    """新照片寫入完成後先產生 WebP 縮圖，避免第一位使用者等待轉檔。"""
    src_path = INCOMING_DIR / filename
    async with _prewarm_lock:
        try:
            if not src_path.exists():
                return
            thumb_path = THUMB_DIR / f"{filename}.thumb{WEBP_EXTENSION}"
            await _ensure_thumb(thumb_path, _generate_thumbnail, src_path, thumb_path, WEBP_FORMAT)
            gallery_cfg = _load_gallery_config()
            if gallery_cfg.get("enabled", False):
                wm_text = gallery_cfg.get("watermark_text") or GALLERY_CONFIG_DEFAULTS["watermark_text"]
                pub_path = _pub_thumb_path(filename, WEBP_FORMAT)
                await _ensure_thumb(
                    pub_path, _generate_public_thumbnail, src_path, pub_path, wm_text, WEBP_FORMAT,
                )
        except Exception as e:
            logger.warning(f"縮圖預先生成失敗 {filename}: {e}")


def _schedule_prewarm(filename: str) -> None:
    task = asyncio.create_task(_prewarm_thumbs(filename))
    _prewarm_tasks.add(task)
    task.add_done_callback(_prewarm_tasks.discard)


def _write_thumb(thumb_path: Path, data: bytes) -> None:
    """先寫暫存檔再替換，避免請求讀到寫到一半的縮圖。"""
    tmp_path = thumb_path.with_name(f"{thumb_path.name}.tmp")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, thumb_path)


def _open_for_thumb(src_path: Path, mode: str) -> Image.Image:
    img = Image.open(io.BytesIO(src_path.read_bytes()))
    img.draft("RGB", (THUMB_SIZE * 2, THUMB_SIZE * 2))  # JPEG 縮減解碼，非 JPEG 無作用
    return ImageOps.exif_transpose(img).convert(mode)


def _generate_thumbnail(src_path: Path, thumb_path: Path, fmt: str = "WEBP") -> None:
    img = _open_for_thumb(src_path, "RGB")
    img.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
    buf = io.BytesIO()
    if fmt == JPEG_FORMAT:
        img.save(buf, JPEG_FORMAT, quality=THUMB_JPEG_QUALITY, optimize=True)
    else:
        img.save(buf, WEBP_FORMAT, quality=72, method=4)
    _write_thumb(thumb_path, buf.getvalue())


def _template_webp_path(template_id: str) -> Path:
    return THUMB_DIR / f"{template_id}{WEBP_EXTENSION}"


def _generate_template_webp(src_path: Path, webp_path: Path) -> None:
    img = Image.open(io.BytesIO(src_path.read_bytes())).convert("RGBA")
    buf = io.BytesIO()
    img.save(buf, WEBP_FORMAT, lossless=True, method=WEBP_METHOD)
    webp_path.parent.mkdir(parents=True, exist_ok=True)
    webp_path.write_bytes(buf.getvalue())


async def _template_image_response(template_id: str, request: Request) -> Response:
    template_path = _template_path(template_id)
    accept = request.headers.get("accept", "")
    if WEBP_MEDIA_TYPE in accept:
        webp_path = _template_webp_path(template_id)
        try:
            await _ensure_thumb(webp_path, _generate_template_webp, template_path, webp_path)
        except Exception as e:
            logger.error(f"模板 WebP 預覽生成失敗 {template_id}: {e}")
            raise HTTPException(status_code=500, detail="模板預覽生成失敗")
        return _cached_file_response(webp_path, request, WEBP_MEDIA_TYPE, TEMPLATE_CACHE_CONTROL)
    return _cached_file_response(template_path, request, PNG_MEDIA_TYPE, TEMPLATE_CACHE_CONTROL)


@functools.lru_cache(maxsize=1)
def _wm_font_paths() -> tuple:
    paths = [p for p in WM_FONT_CANDIDATES[:-3] if os.path.exists(p)]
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
    paths += [p for p in WM_FONT_CANDIDATES[-3:] if os.path.exists(p)]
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


def _pub_thumb_path(filename: str, fmt: str = WEBP_FORMAT) -> Path:
    """以 MD5 hash 產生公開縮圖快取路徑，避免中文/特殊字元問題。"""
    key = hashlib.md5(filename.encode("utf-8")).hexdigest()
    extension = WEBP_EXTENSION if fmt == WEBP_FORMAT else JPEG_EXTENSION
    return THUMB_DIR / f"pub_{key}{extension}"


def _generate_public_thumbnail(
    src_path: Path,
    thumb_path: Path,
    watermark_text: str = "",
    fmt: str = WEBP_FORMAT,
) -> None:
    """縮圖 + 浮水印，供公開照片集使用（與管理端縮圖分開快取）。"""
    img = _open_for_thumb(src_path, "RGBA")
    img.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
    w, h = img.size

    font_size = max(13, w // 16)
    font = _wm_font(font_size)
    text = watermark_text or GALLERY_CONFIG_DEFAULTS["watermark_text"]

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
    if fmt == JPEG_FORMAT:
        result.save(buf, JPEG_FORMAT, quality=THUMB_JPEG_QUALITY, optimize=True)
    else:
        result.save(buf, WEBP_FORMAT, quality=72, method=4)
    _write_thumb(thumb_path, buf.getvalue())


@app.get(f"{API_ADMIN_PREFIX}/incoming/thumb/{{filename}}", tags=["Incoming"])
async def get_incoming_thumb(
    filename: str,
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    _require_auth(pb_session)
    if not validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    src_path = INCOMING_DIR / filename
    if not src_path.exists():
        raise HTTPException(status_code=404, detail=f"找不到照片: {filename}")
    try:
        src_path.resolve().relative_to(INCOMING_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="路徑驗證失敗")

    fmt = WEBP_FORMAT if WEBP_MEDIA_TYPE in request.headers.get("accept", "") else JPEG_FORMAT
    extension = WEBP_EXTENSION if fmt == WEBP_FORMAT else JPEG_EXTENSION
    thumb_path = THUMB_DIR / f"{filename}.thumb{extension}"
    if not thumb_path.exists():
        try:
            await _ensure_thumb(thumb_path, _generate_thumbnail, src_path, thumb_path, fmt)
        except Exception as e:
            logger.error(f"縮圖生成失敗 {filename}: {e}")
            raise HTTPException(status_code=500, detail="縮圖生成失敗")

    return _cached_file_response(
        thumb_path,
        request,
        WEBP_MEDIA_TYPE if fmt == WEBP_FORMAT else JPEG_MEDIA_TYPE,
        THUMB_CACHE_CONTROL,
    )


@app.delete(f"{API_ADMIN_PREFIX}/incoming/{{filename}}", tags=["Incoming"])
async def delete_incoming(filename: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_auth(pb_session)
    if not validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    file_path = INCOMING_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"找不到照片: {filename}")
    try:
        file_path.resolve().relative_to(INCOMING_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="檔案路徑驗證失敗")
    file_path.unlink()
    _photo_announcer.forget(filename)
    for thumb_path in (
        THUMB_DIR / f"{filename}.thumb{WEBP_EXTENSION}",
        THUMB_DIR / f"{filename}.thumb{JPEG_EXTENSION}",
    ):
        if thumb_path.exists():
            thumb_path.unlink()
    for fmt in (WEBP_FORMAT, JPEG_FORMAT):
        pub_thumb = _pub_thumb_path(filename, fmt)
        if pub_thumb.exists():
            pub_thumb.unlink()
    _gallery_list_cache.clear()
    if filename in _photo_codes:
        code = _photo_codes.pop(filename)
        _code_to_file.pop(code, None)
        _save_photo_codes()
    return {"message": f"已刪除 {filename}", "filename": filename}


@app.delete(f"{API_ADMIN_PREFIX}/incoming", tags=["Incoming"])
async def clear_incoming(
    body: Optional[PasswordConfirmRequest] = None, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    # 一次刪除所有照片與取件碼且無法復原：與備份還原一樣再次確認密碼
    username = _require_auth(pb_session)
    await _confirm_password(username, body.password if body else None)
    deleted, errors = [], []
    for p in INCOMING_DIR.iterdir():
        if p.suffix.lower() in SUPPORTED_IMAGE_FORMATS:
            try:
                p.unlink()
                _photo_announcer.forget(p.name)
                deleted.append(p.name)
                for thumb_path in [
                    THUMB_DIR / f"{p.name}.thumb{WEBP_EXTENSION}",
                    THUMB_DIR / f"{p.name}.thumb{JPEG_EXTENSION}",
                ]:
                    if thumb_path.exists():
                        thumb_path.unlink()
                for fmt in (WEBP_FORMAT, JPEG_FORMAT):
                    pub_thumb = _pub_thumb_path(p.name, fmt)
                    if pub_thumb.exists():
                        pub_thumb.unlink()
                if p.name in _photo_codes:
                    code = _photo_codes.pop(p.name)
                    _code_to_file.pop(code, None)
            except Exception as e:
                errors.append(f"{p.name}: {e}")
    _gallery_list_cache.clear()
    if deleted:
        _save_photo_codes()
    logger.warning("⚠ %s 清空了所有照片（%d 張）", username, len(deleted))
    return {"deleted": deleted, "errors": errors, "count": len(deleted)}


@app.post(f"{API_ADMIN_PREFIX}/upload-incoming", tags=["Incoming"])
async def upload_incoming(
    file: UploadFile = File(...),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    _require_auth(pb_session)
    if not file.filename:
        raise HTTPException(status_code=400, detail="檔案名稱為空")
    ext = Path(file.filename).suffix.lower()
    if ext not in SUPPORTED_IMAGE_FORMATS:
        raise HTTPException(status_code=400, detail=f"不支援的格式（{ext}）")
    content = await _read_upload_limited(file, MAX_FILE_SIZE_BYTES, "檔案超過 50MB 限制")
    loop = asyncio.get_running_loop()
    if not await loop.run_in_executor(None, photo_metadata.is_supported_photo, content):
        raise HTTPException(status_code=400, detail="檔案不是有效的 JPG／PNG 照片")
    raw_stem = re.sub(r'[^\w\-]', '', Path(file.filename).stem)[:32] or 'photo'
    ts = int(time.time() * 1000)
    safe_name = f"{ts}_{raw_stem}{ext}"
    dest = INCOMING_DIR / safe_name
    suffix = 0
    while dest.exists():
        suffix += 1
        safe_name = f"{ts}_{raw_stem}_{suffix}{ext}"
        dest = INCOMING_DIR / safe_name
    try:
        await loop.run_in_executor(None, dest.write_bytes, content)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"儲存失敗: {e}")
    code = _assign_code(safe_name)
    await _photo_announcer.announce(safe_name, code)
    logger.info(f"✓ 管理員上傳照片: {safe_name}")
    return {"filename": safe_name, "code": code}


@app.post(f"{API_ADMIN_PREFIX}/open-incoming-folder", tags=["Incoming"])
async def open_incoming_folder(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    # 使用 TCP 連線來源 IP（不信任可被偽造的 Host header），防止 ngrok 環境下的 Host 偽造
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="此功能僅限本機存取")
    folder = INCOMING_DIR.resolve()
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


# ==================== ngrok 外網穿透 API ====================

@app.get(f"{API_ADMIN_PREFIX}/ngrok/status", tags=["Ngrok"])
async def get_ngrok_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    return {"active": ngrok_is_active(), "public_url": get_tunnel_url(), "has_token": _load_ngrok_token() is not None, "domain": _load_ngrok_domain()}


class NgrokTokenRequest(BaseModel):
    auth_token: str


class NgrokDomainRequest(BaseModel):
    domain: str = ""


@app.post(f"{API_ADMIN_PREFIX}/ngrok/domain", tags=["Ngrok"])
async def save_ngrok_domain(request: NgrokDomainRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可修改 ngrok 設定")
    try:
        domain = normalize_domain(request.domain)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        _save_ngrok_domain(domain)
    except Exception as e:
        logger.error(f"ngrok 自訂網域儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="自訂網域儲存失敗")
    return {"domain": domain, "message": "自訂網域已儲存" if domain else "自訂網域已清除"}


@app.post(f"{API_ADMIN_PREFIX}/ngrok/token", tags=["Ngrok"])
async def save_ngrok_token(request: NgrokTokenRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_super_admin(pb_session, "僅 admin 可修改 ngrok 設定")
    if not request.auth_token.strip():
        raise HTTPException(status_code=400, detail="Auth Token 不得為空")
    try:
        _save_ngrok_token(request.auth_token.strip())
        return {"message": "ngrok Auth Token 已儲存"}
    except Exception as e:
        logger.error(f"ngrok token 儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="Token 儲存失敗")


class NgrokTrafficPolicyRequest(BaseModel):
    yaml: str = Field(default="", max_length=NGROK_TRAFFIC_POLICY_MAX_BYTES)


class NgrokTrafficPolicySaveRequest(NgrokTrafficPolicyRequest):
    password: Optional[str] = Field(default=None, max_length=BACKUP_PASSWORD_MAX_LENGTH)


def _traffic_policy_summary(policy: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not policy:
        return {"enabled": False, "rules": 0, "actions": []}
    actions = sorted({
        str(action.get("type"))
        for rules in policy.values() for rule in rules for action in rule.get("actions", [])
    })
    return {"enabled": True, "rules": sum(len(rules) for rules in policy.values()), "actions": actions}


@app.get(f"{API_ADMIN_PREFIX}/ngrok/traffic-policy", tags=["Ngrok"])
async def get_ngrok_traffic_policy(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可檢視 ngrok Traffic Policy")
    text = ngrok_policy.load_policy_text(NGROK_TRAFFIC_POLICY_FILE)
    error = None
    try:
        summary = _traffic_policy_summary(ngrok_policy.parse_policy(text))
    except ngrok_policy.PolicyValidationError as e:
        summary, error = _traffic_policy_summary(None), str(e)
    return {
        "yaml": text,
        "summary": summary,
        "error": error,
        "tunnel_active": ngrok_is_active(),
        "max_bytes": NGROK_TRAFFIC_POLICY_MAX_BYTES,
        "templates": ngrok_policy.TEMPLATES,
    }


@app.post(f"{API_ADMIN_PREFIX}/ngrok/traffic-policy/validate", tags=["Ngrok"])
async def validate_ngrok_traffic_policy(request: NgrokTrafficPolicyRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可修改 ngrok Traffic Policy")
    try:
        policy = ngrok_policy.parse_policy(request.yaml)
    except ngrok_policy.PolicyValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"valid": True, "summary": _traffic_policy_summary(policy)}


@app.put(f"{API_ADMIN_PREFIX}/ngrok/traffic-policy", tags=["Ngrok"])
async def save_ngrok_traffic_policy(request: NgrokTrafficPolicySaveRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    # 規則可能把管理員自己擋在 ngrok 外，比照存取限制需再次輸入密碼
    username = _require_super_admin(pb_session, "僅 admin 可修改 ngrok Traffic Policy")
    try:
        policy = ngrok_policy.parse_policy(request.yaml)
    except ngrok_policy.PolicyValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _confirm_password(username, request.password)
    try:
        ngrok_policy.save_policy_text(request.yaml, NGROK_TRAFFIC_POLICY_FILE)
    except OSError as e:
        logger.error(f"ngrok Traffic Policy 儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="Traffic Policy 儲存失敗")
    summary = _traffic_policy_summary(policy)
    logger.warning(
        f"⚠ {username} 更新 ngrok Traffic Policy：{summary['rules']} 條規則"
        + (f"（{', '.join(summary['actions'])}）" if summary["actions"] else "（已清除）")
    )
    applied, apply_error = None, None
    if ngrok_is_active():
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, update_traffic_policy, policy)
            applied = True
        except RuntimeError as e:
            applied, apply_error = False, str(e)
            logger.warning(f"⚠ ngrok Traffic Policy 即時更新失敗，下次啟動時套用: {e}")
    if applied is True:
        message = "已儲存，並已套用到執行中的 ngrok"
    elif applied is False:
        message = "已儲存，但無法即時套用到執行中的 ngrok，請停止後重新啟動 ngrok"
    else:
        message = "已儲存，下次啟動 ngrok 時套用"
    return {"summary": summary, "applied": applied, "apply_error": apply_error, "message": message}


@app.post(f"{API_ADMIN_PREFIX}/ngrok/start", tags=["Ngrok"])
async def start_ngrok(request: NgrokStartRequest, http_request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    # 優先使用 uvicorn 實際監聽的 port，避免與 PORT 設定不一致
    server = http_request.scope.get("server")
    port = server[1] if server and server[1] else (request.port or NGROK_DEFAULT_PORT)
    if cloudflared_manager.is_running():
        raise HTTPException(status_code=409, detail="Cloudflare Tunnel 執行中，請先停止再啟動 ngrok")
    token = _load_ngrok_token()
    if token is None:
        raise HTTPException(status_code=400, detail="請先設定 ngrok Auth Token，或透過環境變數 NGROK_AUTHTOKEN 注入")
    try:
        traffic_policy = ngrok_policy.load_policy(NGROK_TRAFFIC_POLICY_FILE)
    except ngrok_policy.PolicyValidationError as e:
        # 不在防護規則壞掉時默默以「沒有防護」啟動
        raise HTTPException(status_code=400, detail=f"ngrok Traffic Policy 有誤，請先修正：{e}")
    try:
        loop = asyncio.get_running_loop()
        public_url = await loop.run_in_executor(
            None, functools.partial(start_tunnel, port, token, _load_ngrok_domain(), traffic_policy)
        )
        return {
            "active": True,
            "public_url": public_url,
            "traffic_policy": traffic_policy is not None,
            "message": "ngrok 隧道啟動成功" + ("（已套用 Traffic Policy）" if traffic_policy else ""),
        }
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post(f"{API_ADMIN_PREFIX}/ngrok/stop", tags=["Ngrok"])
async def stop_ngrok(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, stop_tunnel)
    return {"active": False, "public_url": None, "message": "ngrok 隧道已關閉"}


# ==================== Cloudflare Tunnel 外網發布 API ====================

def _server_port(http_request: Request) -> int:
    # 優先使用 uvicorn 實際監聽的 port，避免與 PORT 設定不一致
    server = http_request.scope.get("server")
    return server[1] if server and server[1] else NGROK_DEFAULT_PORT


def _cloudflare_status_payload(port: int) -> Dict[str, Any]:
    mode, token, hostname = _cloudflare_settings()
    binary = cloudflared_manager.find_binary(CLOUDFLARED_BIN_DIR)
    state = cloudflared_manager.status()
    return {
        **state,
        "configured_mode": mode,
        "has_token": token is not None,
        "token_from_env": _cloudflare_env_token() is not None,
        "hostname": hostname,
        "hostname_from_env": _cloudflare_env_hostname() is not None,
        "binary_found": binary is not None,
        "binary_version": cloudflared_manager.binary_version(binary) if binary else None,
        "can_download": cloudflared_manager.download_asset_name() is not None,
        "port": port,
        "ingress_mismatch": cloudflared_manager.ingress_port_mismatch(port) if state["active"] else None,
        "ngrok_active": ngrok_is_active(),
    }


@app.get(f"{API_ADMIN_PREFIX}/cloudflare/status", tags=["Cloudflare"])
async def get_cloudflare_status(http_request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _cloudflare_status_payload, _server_port(http_request))


class CloudflareConfigRequest(BaseModel):
    mode: Literal["quick", "token"] = "quick"
    token: str = Field(default="", max_length=CLOUDFLARE_TOKEN_INPUT_MAX_LENGTH)   # 空字串 = 沿用已儲存的 Token
    hostname: str = Field(default="", max_length=CLOUDFLARE_HOSTNAME_INPUT_MAX_LENGTH)


@app.post(f"{API_ADMIN_PREFIX}/cloudflare/config", tags=["Cloudflare"])
async def save_cloudflare_config(request: CloudflareConfigRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可修改 Cloudflare Tunnel 設定")
    try:
        token = cloudflared_manager.normalize_token(request.token)
        hostname = cloudflared_manager.normalize_hostname(request.hostname)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    cfg = _read_cloudflare_config()
    cfg["mode"] = request.mode
    if token:
        cfg["token"] = token
    if hostname:
        cfg["hostname"] = hostname
    else:
        cfg.pop("hostname", None)
    try:
        _write_cloudflare_config(cfg)
    except OSError as e:
        logger.error(f"Cloudflare Tunnel 設定儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="Cloudflare Tunnel 設定儲存失敗")
    mode, saved_token, saved_hostname = _cloudflare_settings()
    return {"mode": mode, "has_token": saved_token is not None, "hostname": saved_hostname,
            "message": "Cloudflare Tunnel 設定已儲存"}


@app.post(f"{API_ADMIN_PREFIX}/cloudflare/install", tags=["Cloudflare"])
async def install_cloudflared(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可下載 cloudflared")
    loop = asyncio.get_running_loop()
    try:
        path = await loop.run_in_executor(None, cloudflared_manager.install_binary, CLOUDFLARED_BIN_DIR)
    except cloudflared_manager.CloudflaredError as e:
        raise HTTPException(status_code=500, detail=str(e))
    version = await loop.run_in_executor(None, cloudflared_manager.binary_version, path)
    logger.warning(f"⚠ {username} 下載 cloudflared {version or ''}")
    return {"binary_found": True, "binary_version": version, "message": f"cloudflared {version or ''} 已下載"}


@app.post(f"{API_ADMIN_PREFIX}/cloudflare/start", tags=["Cloudflare"])
async def start_cloudflare(http_request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    if ngrok_is_active():
        raise HTTPException(status_code=409, detail="ngrok 執行中，請先停止 ngrok 再啟動 Cloudflare Tunnel")
    port = _server_port(http_request)
    mode, token, hostname = _cloudflare_settings()
    if mode == "token" and token is None:
        raise HTTPException(status_code=400, detail="請先設定 Tunnel Token，或透過環境變數 CLOUDFLARE_TUNNEL_TOKEN 注入")
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, functools.partial(
            cloudflared_manager.start, port, mode, token, hostname, CLOUDFLARED_BIN_DIR,
        ))
    except cloudflared_manager.CloudflaredError as e:
        raise HTTPException(status_code=500, detail=str(e))
    payload = await loop.run_in_executor(None, _cloudflare_status_payload, port)
    payload["message"] = "Cloudflare Tunnel 啟動成功" if payload["public_url"] else \
        "Cloudflare Tunnel 已連線，但沒有取得公開網域：請在設定填入 Cloudflare 後台設定的網域"
    return payload


@app.post(f"{API_ADMIN_PREFIX}/cloudflare/stop", tags=["Cloudflare"])
async def stop_cloudflare(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, cloudflared_manager.stop)
    return {"active": False, "public_url": None, "message": "Cloudflare Tunnel 已關閉"}


# ==================== LINE BOT API ====================

@app.get(f"{API_ADMIN_PREFIX}/line/config", tags=["LINE"])
async def get_line_config(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    configured = line_bot.is_configured()
    base = _get_public_base_url()
    webhook_url = f"{base}/api/line/webhook" if base else ""
    return {"configured": configured, "webhook_url": webhook_url}


@app.post(f"{API_ADMIN_PREFIX}/line/config", tags=["LINE"])
async def save_line_config(request: LineConfigRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_super_admin(pb_session, "僅 admin 可修改 LINE BOT 設定")
    if not request.channel_secret or not request.channel_access_token:
        raise HTTPException(status_code=400, detail="Channel Secret 與 Access Token 不得為空")
    try:
        _save_line_config(request.channel_secret, request.channel_access_token)
        _init_line_bot({"channel_secret": request.channel_secret, "channel_access_token": request.channel_access_token})
        return {"message": "LINE BOT 設定已儲存並套用"}
    except Exception as e:
        logger.error(f"LINE BOT 設定儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="LINE BOT 設定失敗，請檢查憑證是否正確")


# ==================== 照片取件頁面 ====================

@app.get(PICKUP_PAGE_ROUTE, response_class=HTMLResponse, tags=["Photo Pickup"])
async def get_pickup_page(request: Request) -> HTMLResponse:
    """網頁取件：輸入取件碼領取照片（LINE Bot 以外的另一個入口）。"""
    try:
        return HTMLResponse(_apply_nonce(_with_public_theme(_get_html("pickup.html")), request.state.csp_nonce))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")


@app.post(API_PICKUP_ROUTE, tags=["Photo Pickup"])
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
    if not _origin_allowed(request):
        raise HTTPException(status_code=403, detail="不允許的來源")
    try:
        payload = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="格式錯誤")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="格式錯誤")
    try:
        code, _ = _resolve_pickup_code(request, payload.get("code"))
    except _PickupNotFound:
        raise HTTPException(status_code=404, detail=PICKUP_NOT_FOUND_DETAIL)
    return {"download_url": f"/download/{code}"}


@app.get("/download/{code}", tags=["Photo Pickup"])
async def photo_download_page(code: str, request: Request) -> HTMLResponse:
    try:
        code, _ = _resolve_pickup_code(request, code)
    except _PickupNotFound:
        return HTMLResponse(
            "<!DOCTYPE html><html lang='zh-TW'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<meta name='robots' content='noindex, nofollow, noarchive, noimageindex'>"
            "<title>找不到照片</title></head><body>"
            "<h3>找不到照片，取件碼可能已過期或不存在。</h3>"
            f"<p><a href='{PICKUP_PAGE_ROUTE}'>重新輸入取件碼</a></p></body></html>",
            status_code=404,
        )
    try:
        html = _apply_nonce(_with_public_theme(_get_html("download.html")), request.state.csp_nonce).replace(
            "{code}", code
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="頁面不存在")
    return HTMLResponse(html)


@app.get("/api/photo/{code}", tags=["Photo Pickup"])
async def serve_photo(code: str, request: Request, dl: int = 0) -> StreamingResponse:
    """取件原圖：移除 EXIF／GPS／XMP 等中繼資料後提供（影像資料不重新編碼）。

    管理端 /static/incoming/ 仍是相機原檔；這裡是公開取件出口，不得改回直接回傳原檔。
    """
    try:
        _, file_path = _resolve_pickup_code(request, code)
    except _PickupNotFound:
        raise HTTPException(status_code=404, detail=PICKUP_NOT_FOUND_DETAIL)
    try:
        cleaned = await asyncio.get_running_loop().run_in_executor(
            None, photo_metadata.plan_clean_photo, file_path
        )
    except Exception as e:
        logger.error(f"取件照片中繼資料移除失敗 {file_path.name}: {e}")
        raise HTTPException(status_code=422, detail="照片檔案已損壞，請洽現場人員")
    filename = file_path.name
    ext = file_path.suffix.lower()
    media_type = {"png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(ext.lstrip("."), "image/jpeg")
    disposition = f"attachment; filename*=UTF-8''{quote(filename)}" if dl else "inline"
    return StreamingResponse(
        cleaned.iter_bytes(),  # 同步產生器由 Starlette 放到 threadpool 讀檔
        media_type=media_type,
        headers={"Content-Disposition": disposition, "Content-Length": str(cleaned.size)},
    )


@app.get("/api/photo/{code}/thumb", tags=["Photo Pickup"])
async def serve_photo_thumb(code: str, request: Request) -> Response:
    """取件預覽縮圖（480px，無浮水印）：依 Accept header 回傳 WebP 或 JPEG，相容 iOS 13 等不支援 WebP 的瀏覽器。"""
    try:
        _, src_path = _resolve_pickup_code(request, code)
    except _PickupNotFound:
        raise HTTPException(status_code=404, detail=PICKUP_NOT_FOUND_DETAIL)
    filename = src_path.name

    accept = request.headers.get("accept", "")
    if "image/webp" in accept:
        thumb_path = THUMB_DIR / f"{filename}.thumb.webp"
        media_type = "image/webp"
        fmt = "WEBP"
    else:
        thumb_path = THUMB_DIR / f"{filename}.thumb.jpg"
        media_type = "image/jpeg"
        fmt = "JPEG"

    if not thumb_path.exists():
        try:
            await _ensure_thumb(thumb_path, _generate_thumbnail, src_path, thumb_path, fmt)
        except Exception as e:
            logger.error(f"取件縮圖生成失敗 {filename}: {e}")
            raise HTTPException(status_code=500, detail="縮圖生成失敗")
    return _cached_file_response(thumb_path, request, media_type, THUMB_CACHE_CONTROL)


# ==================== 系統重置 API ====================

# ==================== 模板 / 自拍活動 API ====================

def _template_view(tpl: Dict[str, Any]) -> Dict[str, Any]:
    view = {k: tpl[k] for k in ("id", "name", "width", "height", "slots")}
    view["mirror_rows"] = bool(tpl.get("mirror_rows"))
    view["photo_count"] = len(template_service.photo_groups(tpl))
    view["image_version"] = int(tpl.get("image_version", 0))
    return view


def _customer_template_view(tpl: Dict[str, Any]) -> Dict[str, Any]:
    """客戶端只看到「每張照片」一個代表槽位（共用照片的槽位只算一張），依拍攝順序排列。"""
    view = {k: tpl[k] for k in ("id", "name", "width", "height")}
    view["image_version"] = int(tpl.get("image_version", 0))
    view["slots"] = [
        {k: group[0][k] for k in ("slot_id", "x", "y", "width", "height")}
        for group in template_service.photo_groups(tpl)
    ]
    return view


_TEMPLATE_NAME_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f<>\"'`\\/]")


def _clean_template_name(raw: str) -> str:
    """模板名稱可用中文、空白與一般標點；去掉控制字元與 HTML/路徑相關符號。"""
    return re.sub(r"\s+", " ", _TEMPLATE_NAME_FORBIDDEN.sub("", raw or "")).strip()[:TEMPLATE_NAME_MAX_LENGTH]


def _validated_slots(slots: List["SlotItem"], width: int, height: int) -> List[Dict[str, Any]]:
    if not 1 <= len(slots) <= TEMPLATE_MAX_SLOTS:
        raise HTTPException(status_code=400, detail=f"相片框數量必須介於 1 到 {TEMPLATE_MAX_SLOTS}")
    if len({s.slot_id for s in slots}) != len(slots) or any(s.slot_id < 1 for s in slots):
        raise HTTPException(status_code=400, detail="slot_id 必須為不重複的正整數")
    for s in slots:
        if s.x < 0 or s.y < 0 or s.width < 1 or s.height < 1 \
                or s.x + s.width > width or s.y + s.height > height:
            raise HTTPException(status_code=400, detail=f"相片框 {s.slot_id} 超出模板範圍")
    photos = [s.photo for s in slots]
    if any(p is not None for p in photos):
        if any(p is None for p in photos) or sorted(set(photos)) != list(range(1, len(set(photos)) + 1)):
            raise HTTPException(status_code=400, detail="拍攝順序必須是從 1 開始的連續數字")
    return [
        s.model_dump(exclude_none=True)
        for s in sorted(slots, key=lambda s: s.slot_id)
    ]


@app.get(f"{API_ADMIN_PREFIX}/selfie-settings", tags=["Selfie"])
async def get_selfie_settings(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    return _load_selfie_config()


@app.post(f"{API_ADMIN_PREFIX}/selfie-settings", tags=["Selfie"])
async def update_selfie_settings(
    request: SelfieSettingsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    _require_auth(pb_session)
    _save_selfie_config({"enabled": request.enabled})
    return {"message": "自拍活動設定已儲存"}


@app.get(f"{API_ADMIN_PREFIX}/templates", tags=["Templates"])
async def list_templates(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_auth(pb_session)
    return {"templates": [_template_view(t) for t in _load_templates().values()]}


async def _read_template_upload(file: UploadFile) -> Tuple[bytes, int, int, List[Dict[str, int]]]:
    content = await file.read(TEMPLATE_MAX_BYTES + 1)
    if len(content) > TEMPLATE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="模板檔案過大")
    loop = asyncio.get_running_loop()
    try:
        width, height, slots = await loop.run_in_executor(None, template_service.analyze_template, content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return content, width, height, slots[:TEMPLATE_MAX_SLOTS]


@app.post(f"{API_ADMIN_PREFIX}/templates", tags=["Templates"], summary="上傳模板並自動偵測透明槽位")
async def upload_template(
    file: UploadFile = File(...),
    name: str = Form(default=""),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """沒有透明區域的 PNG 也接受（相片框數為 0），之後在編輯器自己畫框；0 個框的模板不會出現在客戶端。"""
    _require_auth(pb_session)
    content, width, height, slots = await _read_template_upload(file)
    templates = _load_templates()
    template_id = f"{TEMPLATE_ID_PREFIX}{secrets.token_hex(6)}"
    safe_name = _clean_template_name(name or Path(file.filename or "").stem) or "template"
    try:
        _template_path(template_id).write_bytes(content)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"儲存失敗: {e}")
    tpl = {
        "id": template_id, "name": safe_name, "width": width, "height": height, "slots": slots,
        "mirror_rows": template_service.looks_mirrored(slots) if slots else False,
    }
    _save_templates({**templates, template_id: tpl})
    logger.info(f"✓ 模板已上傳: {template_id}（{len(slots)} 個槽位）")
    return _template_view(tpl)


@app.put(f"{API_ADMIN_PREFIX}/templates/{{template_id}}", tags=["Templates"], summary="編輯模板名稱與相片框")
async def update_template(
    template_id: str,
    request: TemplateUpdateRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    _require_auth(pb_session)
    tpl = _get_template_or_404(template_id)
    updated = dict(tpl)
    if request.name is not None:
        name = _clean_template_name(request.name)
        if not name:
            raise HTTPException(status_code=400, detail="模板名稱不可空白")
        updated["name"] = name
    if request.slots is not None:
        updated["slots"] = _validated_slots(request.slots, tpl["width"], tpl["height"])
    if request.mirror_rows is not None:
        updated["mirror_rows"] = request.mirror_rows
    _save_templates({**_load_templates(), template_id: updated})
    return _template_view(updated)


@app.post(f"{API_ADMIN_PREFIX}/templates/{{template_id}}/slots", tags=["Templates"], summary="微調模板槽位")
async def update_template_slots(
    template_id: str,
    request: TemplateSlotsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    _require_auth(pb_session)
    tpl = _get_template_or_404(template_id)
    updated = {**tpl, "slots": _validated_slots(request.slots, tpl["width"], tpl["height"])}
    if request.mirror_rows is not None:
        updated["mirror_rows"] = request.mirror_rows
    _save_templates({**_load_templates(), template_id: updated})
    return _template_view(updated)


@app.post(f"{API_ADMIN_PREFIX}/templates/replace-image", tags=["Templates"], summary="更換模板底圖（保留相片框）")
async def replace_template_image(
    template_id: str = Form(...),
    file: UploadFile = File(...),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """換上新的 PNG；尺寸不同時相片框依比例縮放。原本沒有框的模板會改用新圖偵測到的框。"""
    _require_auth(pb_session)
    tpl = _get_template_or_404(template_id)
    content, width, height, detected = await _read_template_upload(file)
    if tpl["slots"]:
        slots = template_service.scale_slots(tpl["slots"], (tpl["width"], tpl["height"]), (width, height))
    else:
        slots = detected
    try:
        _template_path(template_id).write_bytes(content)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"儲存失敗: {e}")
    _template_webp_path(template_id).unlink(missing_ok=True)
    updated = {
        **tpl, "width": width, "height": height, "slots": slots,
        # 圖片網址帶上版本號，瀏覽器才不會沿用快取裡的舊底圖
        "image_version": int(tpl.get("image_version", 0)) + 1,
    }
    _save_templates({**_load_templates(), template_id: updated})
    return _template_view(updated)


@app.delete(f"{API_ADMIN_PREFIX}/templates/{{template_id}}", tags=["Templates"])
async def delete_template(template_id: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    _require_auth(pb_session)
    _get_template_or_404(template_id)
    _template_path(template_id).unlink(missing_ok=True)
    _template_webp_path(template_id).unlink(missing_ok=True)
    _save_templates({k: v for k, v in _load_templates().items() if k != template_id})
    return {"message": "模板已刪除"}


@app.get(f"{API_ADMIN_PREFIX}/templates/{{template_id}}/image", tags=["Templates"])
async def get_template_image_admin(
    template_id: str,
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    _require_auth(pb_session)
    _get_template_or_404(template_id)
    return await _template_image_response(template_id, request)


@app.get(f"{API_CUSTOMER_PREFIX}/templates", tags=["Selfie"], summary="客戶端：可用模板列表")
async def customer_list_templates(request: Request) -> Dict[str, Any]:
    if not _check_template_rate_limit(_get_client_ip(request)):
        raise HTTPException(status_code=429, detail="請求過於頻繁，請稍後再試")
    if not _load_selfie_config()["enabled"]:
        return {"enabled": False, "templates": []}
    return {
        "enabled": True,
        "templates": [_customer_template_view(t) for t in _load_templates().values() if t["slots"]],
    }


@app.get(f"{API_CUSTOMER_PREFIX}/templates/{{template_id}}/image", tags=["Selfie"])
async def customer_template_image(template_id: str, request: Request) -> Response:
    if not _check_template_rate_limit(_get_client_ip(request)):
        raise HTTPException(status_code=429, detail="請求過於頻繁，請稍後再試")
    if not _load_selfie_config()["enabled"]:
        raise HTTPException(status_code=403, detail="自拍活動尚未開放")
    _get_template_or_404(template_id)
    return await _template_image_response(template_id, request)


def _composite_job(template_id: str, groups: List[List[Dict[str, int]]], raw_photos: List[bytes]) -> str:
    """同步合成並寫入 incoming/，回傳檔名；供 run_in_executor 呼叫。"""
    if sum(composite_service.photo_pixels(data) for data in raw_photos) > COMPOSITE_MAX_REQUEST_PIXELS:
        raise ValueError("照片像素總和過大")
    template = template_service.open_template(_template_path(template_id).read_bytes())
    photos = {}
    for group, data in zip(groups, raw_photos):
        # 一次只解碼一張，而且解碼時就縮到槽位大小（的 COMPOSITE_SLOT_OVERSAMPLE 倍），不保留原尺寸影像
        cover = (
            max(slot["width"] for slot in group) * COMPOSITE_SLOT_OVERSAMPLE,
            max(slot["height"] for slot in group) * COMPOSITE_SLOT_OVERSAMPLE,
        )
        photo = composite_service.decode_photo(data, cover=cover)
        for slot in group:
            photos[slot["slot_id"]] = photo
    slots = [slot for group in groups for slot in group]
    jpeg = composite_service.encode_jpeg(composite_service.compose(template, slots, photos))
    ts = int(time.time() * 1000)
    suffix = 0
    while True:
        name = f"{ts}_selfie{f'_{suffix}' if suffix else ''}.jpg"
        try:
            with open(INCOMING_DIR / name, "xb") as f:
                f.write(jpeg)
            return name
        except FileExistsError:
            suffix += 1


@app.post(f"{API_CUSTOMER_PREFIX}/composite", tags=["Selfie"], summary="客戶端：自拍合成")
async def customer_composite(
    template_id: str = Form(...),
    files: List[UploadFile] = File(...),
) -> Dict[str, Any]:
    # 開放狀態、速率限制與磁碟空間已在 gate_customer_composite 於讀取上傳前檢查；
    # 這裡再確認一次開關，避免上傳途中管理員剛好關閉自拍
    if not _load_selfie_config()["enabled"]:
        raise HTTPException(status_code=403, detail="自拍活動尚未開放")
    tpl = _get_template_or_404(template_id)
    groups = template_service.photo_groups(tpl)
    if len(files) != len(groups):
        raise HTTPException(status_code=400, detail=f"此模板需要 {len(groups)} 張照片")
    loop = asyncio.get_running_loop()
    try:
        async with _composite_semaphore:
            raw_photos = [
                await _read_upload_limited(f, COMPOSITE_MAX_UPLOAD_BYTES, "照片檔案過大")
                for f in files
            ]
            filename = await loop.run_in_executor(None, _composite_job, template_id, groups, raw_photos)
    except ValueError:
        raise HTTPException(status_code=400, detail="照片格式不支援或尺寸過大")
    code = _assign_code(filename)
    await _photo_announcer.announce(filename, code)
    logger.info(f"✓ 客戶自拍合成: {filename}")
    return {"code": code, "download_url": f"/download/{code}"}


# ==================== 系統參數 API ====================

def _scan_route_samples() -> List[str]:
    """現有頁面、API 與靜態目錄的代表路徑（路徑參數以 x 代入），用來避免掃描清單擋到正常網址。"""
    samples = []
    for route in app.router.routes:
        path = getattr(route, "path", "") or ""
        if not path:
            continue
        sample = re.sub(r"\{[^}]+\}", "x", path)
        if isinstance(route, Mount):
            sample = sample.rstrip("/") + "/x"
        samples.append(_normalize_scan_path(sample))
    return samples


def _access_lockout_problem(request: Request, values: Mapping[str, Any]) -> Optional[str]:
    """套用這組設定後，目前這個連線會不會被擋在後台外；會的話回傳原因。"""
    networks = _parse_networks(tuple(values["admin_allowed_networks"]))
    client_ip = _get_client_ip(request)
    if networks and not _is_direct_local_request(request) and not _ip_in_networks(client_ip, networks):
        return f"你目前的連線 IP 是 {client_ip}，不在新的白名單內；儲存後會無法進入後台，請先把它加入白名單"
    if not _origin_allowed(request, list(values["csrf_trusted_origins"])):
        return f"目前使用的網址 {request.headers.get('origin')} 不在信任來源內；儲存後後台將無法操作，請先把它加入"
    return None


def _system_settings_guard(request: Request) -> Callable[[Mapping[str, Any]], None]:
    """儲存前檢查：不能讓目前這個連線被擋在後台外，也不能讓掃描清單擋到現有網址。"""
    def check(values: Mapping[str, Any]) -> None:
        if problem := _access_lockout_problem(request, values):
            raise SettingsValidationError(problem)
        samples = _scan_route_samples()
        for sample in samples:
            if _is_sensitive_scan_path(sample, list(values["scan_sensitive_paths"])):
                raise SettingsValidationError(f"敏感路徑清單會擋到現有網址 {sample}，請移除對應項目")
            for suffix in values["scan_nested_sensitive_suffixes"]:
                if sample.endswith(suffix):
                    raise SettingsValidationError(f"巢狀敏感路徑「{suffix}」會擋到現有網址 {sample}，請移除")
    return check


@app.get(API_ADMIN_SYSTEM_SETTINGS_ROUTE, tags=["System"], summary="系統參數（僅最高管理者）")
async def get_system_settings(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可查看系統參數")
    return {
        "settings": _runtime_settings.describe(),
        "client_ip": _get_client_ip(request),
        "direct_local": _is_direct_local_request(request),
        "forwarded_ip_ignored": _forwarded_ip_ignored(request),
    }


@app.put(API_ADMIN_SYSTEM_SETTINGS_ROUTE, tags=["System"], summary="更新系統參數（僅最高管理者，立即生效）")
async def update_system_settings(
    body: SystemSettingsUpdateRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可修改系統參數")
    if any(_runtime_settings.requires_password(key) for key in body.values):
        if not body.password:
            raise HTTPException(status_code=400, detail="變更後台存取限制需要輸入目前的密碼")
        await _confirm_password(username, body.password)
    try:
        changed = _runtime_settings.update(body.values, check=_system_settings_guard(request))
    except SettingsValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _apply_runtime_settings()
    _audit_note(changed=sorted(changed))
    if changed:
        # 安全相關設定的變更以 WARNING 記錄，避免被調低的日誌等級隱藏
        logger.warning(
            "系統參數已由 %s 變更：%s", username,
            ", ".join(f"{key} {old} → {new}" for key, (old, new) in changed.items()),
        )
    return {
        "settings": _runtime_settings.describe(),
        "client_ip": _get_client_ip(request),
        "direct_local": _is_direct_local_request(request),
        "forwarded_ip_ignored": _forwarded_ip_ignored(request),
        "changed": sorted(changed),
    }


# ==================== 系統日誌 API ====================

def _log_view_params(level: str, q: str, hide_ips: bool) -> Tuple[str, str, bool]:
    level = (level or "DEBUG").strip().upper()
    if level not in LOG_LEVEL_ORDER:
        raise HTTPException(status_code=400, detail="未知的日誌等級")
    q = q or ""
    if len(q) > LOG_VIEW_QUERY_MAX_LENGTH:
        raise HTTPException(status_code=400, detail=f"搜尋文字最多 {LOG_VIEW_QUERY_MAX_LENGTH} 字")
    return level, q, hide_ips


def _log_file_info() -> Dict[str, Any]:
    return {
        "enabled": _log_store.enabled,
        "error": _log_store.error,
        "path": str(_log_store.path),
        "size_bytes": _log_store.total_bytes(),
        "max_bytes": LOG_FILE_MAX_BYTES * (LOG_FILE_BACKUP_COUNT + 1),
        "log_level": _setting("log_level"),
    }


@app.get(API_ADMIN_LOGS_ROUTE, tags=["System"], summary="檢視系統日誌（僅最高管理者）")
async def get_system_logs(
    level: str = "DEBUG", q: str = "", hide_ips: bool = True,
    limit: int = LOG_VIEW_DEFAULT_LIMIT, before: Optional[str] = None, before_keep: int = 0,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可檢視系統日誌")
    level, q, hide_ips = _log_view_params(level, q, hide_ips)
    limit = max(1, min(limit, LOG_VIEW_MAX_LIMIT))
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, functools.partial(
        _log_store.read, min_level=level, query=q, hide_ips=hide_ips,
        limit=limit, before=before, before_keep=before_keep,
    ))
    info = await loop.run_in_executor(None, _log_file_info)
    return {**result, **info}


@app.get(API_ADMIN_LOGS_DOWNLOAD_ROUTE, tags=["System"], summary="下載系統日誌（僅最高管理者）")
async def download_system_logs(
    level: str = "DEBUG", q: str = "", hide_ips: bool = True,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    username = _require_super_admin(pb_session, "僅 admin 可下載系統日誌")
    level, q, hide_ips = _log_view_params(level, q, hide_ips)
    loop = asyncio.get_running_loop()
    content = await loop.run_in_executor(None, functools.partial(
        _log_store.export, min_level=level, query=q, hide_ips=hide_ips,
    ))
    logger.warning("系統日誌已由 %s 下載（等級 ≥ %s，%s IP）", username, level, "遮蔽" if hide_ips else "含")
    filename = f"photobooth-log-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


# ==================== 操作紀錄 API ====================

def _audit_view_params(actor: str, result: str, q: str) -> Tuple[str, str, str]:
    actor = (actor or "").strip()
    result = (result or "").strip()
    q = q or ""
    if result and result not in AUDIT_RESULTS:
        raise HTTPException(status_code=400, detail="未知的結果篩選")
    if len(q) > AUDIT_VIEW_QUERY_MAX_LENGTH or len(actor) > AUDIT_VIEW_QUERY_MAX_LENGTH:
        raise HTTPException(status_code=400, detail=f"搜尋文字最多 {AUDIT_VIEW_QUERY_MAX_LENGTH} 字")
    return actor, result, q


@app.get(API_ADMIN_AUDIT_ROUTE, tags=["System"], summary="檢視後台操作紀錄（僅最高管理者）")
async def get_audit_log(
    actor: str = "", result: str = "", q: str = "",
    limit: int = AUDIT_VIEW_DEFAULT_LIMIT, before_id: Optional[int] = None,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    _require_super_admin(pb_session, "僅 admin 可檢視操作紀錄")
    actor, result, q = _audit_view_params(actor, result, q)
    limit = max(1, min(limit, AUDIT_VIEW_MAX_LIMIT))
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, functools.partial(
        _audit_log.read, actor=actor, result=result, query=q, limit=limit, before_id=before_id,
    ))
    size = await loop.run_in_executor(None, _audit_log.total_bytes)
    return {
        **data,
        "size_bytes": size,
        "max_bytes": AUDIT_LOG_MAX_BYTES * (AUDIT_LOG_BACKUP_COUNT + 1),
        "error": _audit_log.error,
    }


@app.get(API_ADMIN_AUDIT_DOWNLOAD_ROUTE, tags=["System"], summary="下載後台操作紀錄 CSV（僅最高管理者）")
async def download_audit_log(
    actor: str = "", result: str = "", q: str = "",
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    _require_super_admin(pb_session, "僅 admin 可下載操作紀錄")
    actor, result, q = _audit_view_params(actor, result, q)

    def build() -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for row in _audit_log.export_csv_rows(actor=actor, result=result, query=q):
            # 避免以試算表開啟時，帳號名稱等欄位被當成公式執行（CSV injection）
            writer.writerow(["'" + cell if cell[:1] in ("=", "+", "-", "@", "\t", "\r") else cell for cell in row])
        return buffer.getvalue()

    loop = asyncio.get_running_loop()
    content = await loop.run_in_executor(None, build)
    filename = f"photobooth-audit-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(
        # 加 BOM 讓 Excel 以 UTF-8 開啟中文
        content=("\ufeff" + content).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


@app.post(f"{API_ADMIN_PREFIX}/reset", tags=["System"])
async def reset_system(
    body: Optional[PasswordConfirmRequest] = None, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = _require_super_admin(pb_session, "僅 admin 可重置系統")
    # 重置會刪除所有照片、模板與設定且無法復原：再次確認密碼
    await _confirm_password(username, body.password if body else None)
    global _photo_codes, _code_to_file

    results = {}

    # 停止並清除 ngrok 設定
    try:
        if ngrok_is_active():
            stop_tunnel()
        if NGROK_CONFIG_FILE.exists():
            NGROK_CONFIG_FILE.unlink()
        ngrok_policy.clear_policy(NGROK_TRAFFIC_POLICY_FILE)
        try:
            from pyngrok import conf as _ngrok_conf
            _ngrok_conf.get_default().auth_token = None
        except Exception:
            pass
        results["ngrok_config"] = "已清除"
    except Exception as e:
        results["ngrok_config"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 停止並清除 Cloudflare Tunnel 設定（下載的 cloudflared 執行檔在 storage 外，保留）
    try:
        if cloudflared_manager.is_running():
            cloudflared_manager.stop()
        CLOUDFLARE_CONFIG_FILE.unlink(missing_ok=True)
        _log_redactor.invalidate_secrets()
        results["cloudflare_config"] = "已清除"
    except Exception as e:
        results["cloudflare_config"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 清除 LINE BOT 設定
    try:
        if LINE_CONFIG_FILE.exists():
            LINE_CONFIG_FILE.unlink()
        _log_redactor.invalidate_secrets()
        line_bot.reset()
        # 憑證由環境變數提供時不受重置影響，要接回去，否則 LINE BOT 會停到下次重啟
        line_cfg = _load_line_config()
        if line_cfg:
            _init_line_bot(line_cfg)
        results["line_config"] = "已清除（繼續使用環境變數的憑證）" if line_cfg else "已清除"
    except Exception as e:
        results["line_config"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 清除取件碼
    try:
        atomic_write_json(PHOTO_CODES_FILE, {}, indent=None)
        _photo_codes.clear()
        _code_to_file.clear()
        results["photo_codes"] = "已清除"
    except Exception as e:
        results["photo_codes"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 刪除拍攝照片與縮圖快取
    try:
        deleted = 0
        for p in list(INCOMING_DIR.iterdir()):
            if p.is_file():
                p.unlink()
                deleted += 1
        _photo_announcer.clear()
        for t in list(THUMB_DIR.iterdir()):
            if t.is_file():
                t.unlink()
        results["incoming_photos"] = f"已刪除 {deleted} 張"
    except Exception as e:
        results["incoming_photos"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 移除底圖
    try:
        cleared = False
        for name in ("bg.jpg", "bg.webp"):
            p = BG_DIR / name
            if p.exists():
                p.unlink()
                cleared = True
        results["background"] = "已清除" if cleared else "無底圖，略過"
    except Exception as e:
        results["background"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 系統參數恢復預設值（環境變數仍優先）
    try:
        _runtime_settings.reset()
        _apply_runtime_settings()
        results["system_settings"] = "已重置為預設值"
    except Exception as e:
        results["system_settings"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 移除 favicon
    try:
        FAVICON_FILE.unlink(missing_ok=True)
        results["favicon"] = "已清除"
    except Exception as e:
        results["favicon"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 重置首頁文字
    try:
        if INDEX_TEXT_FILE.exists():
            INDEX_TEXT_FILE.unlink()
        results["index_text"] = "已重置為預設值"
    except Exception as e:
        results["index_text"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 重置系統公告設定
    try:
        global _announcement_config_cache
        ANNOUNCEMENT_CONFIG_FILE.unlink(missing_ok=True)
        _announcement_config_cache = None
        results["announcement_config"] = "已重置為預設值"
    except Exception as e:
        results["announcement_config"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 重置 Gallery 設定（含清除 in-memory 快取）
    try:
        global _gallery_config_cache
        if GALLERY_CONFIG_FILE.exists():
            GALLERY_CONFIG_FILE.unlink()
        _gallery_config_cache = None
        _invalidate_public_thumbs()
        results["gallery_config"] = "已重置為預設值"
    except Exception as e:
        results["gallery_config"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 重置自拍活動設定與模板
    try:
        global _selfie_config_cache, _templates_cache
        removed = 0
        for f in TEMPLATES_DIR.iterdir():
            if f.is_file():
                f.unlink()
                removed += 1
        for f in (SELFIE_CONFIG_FILE, TEMPLATES_META_FILE):
            f.unlink(missing_ok=True)
        _selfie_config_cache = None
        _templates_cache = None
        results["selfie"] = f"已重置，刪除 {removed} 個模板" if removed else "已重置為預設值"
    except Exception as e:
        results["selfie"] = f"{RESET_FAILURE_PREFIX}{e}"

    # 清除自訂字型
    try:
        cleared = 0
        for f in FONTS_DIR.iterdir():
            if f.is_file():
                f.unlink()
                cleared += 1
        if FONTS_META_FILE.exists():
            FONTS_META_FILE.unlink()
        results["custom_fonts"] = f"已刪除 {cleared} 個字型" if cleared else "無自訂字型，略過"
    except Exception as e:
        results["custom_fonts"] = f"{RESET_FAILURE_PREFIX}{e}"

    failed = [name for name, outcome in results.items() if outcome.startswith(RESET_FAILURE_PREFIX)]
    if failed:
        _audit_note(failed=failed)
        logger.error("⚠ %s 已執行系統重置，但有 %d 項失敗: %s", username, len(failed), ", ".join(failed))
        message = f"系統重置未完成：{len(failed)} 個項目失敗，請查看下方明細後再試一次"
    else:
        logger.warning("⚠ %s 已執行系統重置", username)
        message = "系統已重置完成"
    return {"ok": not failed, "message": message, "failed": failed, "details": results}


@app.post("/api/line/webhook", tags=["LINE"])
async def line_webhook(request: Request) -> Response:
    signature = request.headers.get("X-Line-Signature", "")
    body = await request.body()
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(
            None, functools.partial(line_bot.handle_webhook, body, signature)
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return Response(content="OK", status_code=200)
