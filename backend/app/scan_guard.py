"""掃描探測的偵測與暫時封鎖。"""

import hashlib
import logging
import math
import posixpath
import re
import secrets
from typing import Dict, List, Optional

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.routing import Match, Mount

from app import app_state, config, web

logger = logging.getLogger(__name__)

# ── 敏感路徑與異常 404 探測 ──────────────────────────────────
_scan_request_log: Dict[str, List[float]] = {}
_not_found_log: Dict[str, List[float]] = {}  # 打錯的網址，與攻擊路徑分開計數
_scan_blocked_until: Dict[str, float] = {}
scan_log_key = secrets.token_bytes(config.SCAN_LOG_KEY_BYTES)


def normalize_scan_path(path: str) -> str:
    return posixpath.normpath(re.sub(r"/+", "/", path)).lower()


def is_sensitive_scan_path(path: str, patterns: Optional[List[str]] = None) -> bool:
    for pattern in (app_state.setting("scan_sensitive_paths") if patterns is None else patterns):
        if pattern.endswith("*"):
            if path.startswith(pattern[:-1]):
                return True
        elif path == pattern or path.startswith(pattern + "/"):
            return True
    return False


def is_nested_sensitive_scan_path(path: str, request: Request) -> bool:
    if not any(path.endswith(suffix) for suffix in app_state.setting("scan_nested_sensitive_suffixes")):
        return False
    if any(path == prefix or path.startswith(prefix + "/") for prefix in config.SCAN_IGNORED_404_PREFIXES):
        return False
    for route in request.app.router.routes:
        if isinstance(route, Mount) and isinstance(route.app, StaticFiles):
            prefix = normalize_scan_path(route.path)
            if path == prefix or path.startswith(prefix + "/"):
                return False
        if route.matches(request.scope)[0] != Match.NONE:
            return False
    return True


def scan_is_blocked(ip: str, now: float) -> bool:
    blocked_until = _scan_blocked_until.get(ip)
    if blocked_until is None:
        return False
    if blocked_until > now:
        return True
    del _scan_blocked_until[ip]
    return False


def is_ignored_missing_path(path: str) -> bool:
    if any(path == prefix or path.startswith(prefix + "/") for prefix in config.SCAN_IGNORED_404_PREFIXES):
        return True
    return re.fullmatch(config.SCAN_IGNORED_404_PATTERN, path) is not None


def record_scan_probe(ip: str, path: str, now: float) -> bool:
    """敏感路徑：正常使用不會碰到，次數門檻很低。回傳這個來源是否已被封鎖。"""
    return _record(_scan_request_log, "scan_block_threshold", ip, path, now)


def record_not_found(ip: str, path: str, now: float) -> bool:
    """不存在的網址：可能只是打錯字，門檻寬鬆。回傳這個來源是否已被封鎖。"""
    return _record(_not_found_log, "scan_not_found_threshold", ip, path, now)


def _record(log: Dict[str, List[float]], threshold_key: str, ip: str, path: str, now: float) -> bool:
    if scan_is_blocked(ip, now):
        return True
    cutoff = now - app_state.setting("scan_detect_window_seconds")
    timestamps = [timestamp for timestamp in log.get(ip, []) if timestamp > cutoff]
    timestamps.append(now)
    if len(timestamps) >= app_state.setting(threshold_key):
        block_seconds = app_state.setting("scan_block_duration_seconds")
        _scan_request_log.pop(ip, None)
        _not_found_log.pop(ip, None)
        _scan_blocked_until[ip] = now + block_seconds
        ip_id = hashlib.blake2s(ip.encode("utf-8"), key=scan_log_key, digest_size=config.SCAN_LOG_DIGEST_BYTES).hexdigest()
        logger.warning(
            "掃描偵測：來源=%s 路徑=%r 封鎖=%s 秒",
            ip_id, path[:config.SCAN_LOG_PATH_MAX_LENGTH], block_seconds,
        )
        return True
    log[ip] = timestamps
    return False


def cleanup_scan_records(now: float) -> None:
    cutoff = now - app_state.setting("scan_detect_window_seconds")
    for log in (_scan_request_log, _not_found_log):
        for ip, timestamps in list(log.items()):
            fresh = [timestamp for timestamp in timestamps if timestamp > cutoff]
            if fresh:
                log[ip] = fresh
            else:
                del log[ip]
    for ip, blocked_until in list(_scan_blocked_until.items()):
        if blocked_until <= now:
            del _scan_blocked_until[ip]


def scan_block_response(request: Request, ip: str, now: float) -> Response:
    """封鎖中的回應：開網頁時顯示一般頁面並說明還要等多久，其他請求回 JSON。"""
    remaining = max(1, math.ceil(_scan_blocked_until[ip] - now))
    headers = {
        "Retry-After": str(remaining), "Cache-Control": "no-store",
        config.RATE_LIMIT_REASON_HEADER: config.RATE_LIMIT_REASON_SCAN,
    }
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        html = web.with_public_theme(web.get_html("blocked.html")).replace("{seconds}", str(remaining))
        return HTMLResponse(web.apply_nonce(html, request.state.csp_nonce), status_code=429, headers=headers)
    return JSONResponse(status_code=429, content={"detail": "請求過於頻繁，請稍後再試"}, headers=headers)
