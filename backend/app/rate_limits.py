"""各公開端點與登入的 IP 速率限制（各自計數，互不佔用）。"""

import ipaddress
import time
from collections import defaultdict
from typing import Dict, List

from app import app_state, config


# ── IP 速率限制（取件查詢與照片；自拍頁版型）：分開計數，互不佔用 ─────
code_request_log: Dict[str, List[float]] = defaultdict(list)
template_request_log: Dict[str, List[float]] = defaultdict(list)
gallery_request_log: Dict[str, List[float]] = defaultdict(list)
# ── IP 速率限制（防止分散式暴力破解登入）────────────────────────
login_request_log: Dict[str, List[float]] = defaultdict(list)
# ── IP 速率限制（客戶自拍合成屬 CPU 密集操作）───────────────────
selfie_request_log: Dict[str, List[float]] = defaultdict(list)


def rate_limit_key(ip: str) -> str:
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


def _allow_request(log: Dict[str, List[float]], ip: str, limit: int, window: float) -> bool:
    """滑動視窗速率限制：window 秒內未達 limit 次就記一次並放行。"""
    key = rate_limit_key(ip)
    now = time.monotonic()
    recent = [t for t in log.get(key, ()) if t > now - window]
    allowed = len(recent) < limit
    if allowed:
        recent.append(now)
    log[key] = recent
    return allowed


def check_login_rate_limit(ip: str) -> bool:
    return _allow_request(login_request_log, ip, app_state.setting("login_rate_limit"), config.LOGIN_RATE_WINDOW)


def check_selfie_rate_limit(ip: str) -> bool:
    return _allow_request(selfie_request_log, ip, app_state.setting("selfie_rate_limit"), config.SELFIE_RATE_WINDOW)


def check_code_rate_limit(ip: str) -> bool:
    return _allow_request(code_request_log, ip, app_state.setting("public_rate_limit"), config.PUBLIC_RATE_WINDOW)


def check_template_rate_limit(ip: str) -> bool:
    return _allow_request(template_request_log, ip, app_state.setting("public_rate_limit"), config.PUBLIC_RATE_WINDOW)


def check_gallery_rate_limit(ip: str) -> bool:
    return _allow_request(gallery_request_log, ip, app_state.setting("public_rate_limit"), config.PUBLIC_RATE_WINDOW)
