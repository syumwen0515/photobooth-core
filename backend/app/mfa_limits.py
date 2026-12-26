"""兩步驟驗證的錯誤次數限制與總覽的安全提醒；只存在記憶體，服務重開後歸零。

驗證碼、復原碼與設定授權碼分開計算，也和密碼分開。同一來源的限制擋住單一裝置亂試；
同一帳號（所有來源合計）的限制擋住換 IP 的猜測。
"""

import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from app import config

TOTP = "totp"
RECOVERY = "recovery"
SETUP_CODE = "setup_code"
_ACCOUNT_LIMITS = {TOTP: config.MFA_TOTP_ACCOUNT_LIMIT, RECOVERY: config.MFA_RECOVERY_ACCOUNT_LIMIT}

_lock = threading.Lock()
_sources: Dict[Tuple[str, str, str], Dict[str, float]] = {}  # (種類, user_id, 來源) → 次數、開始時間、暫停到何時
_accounts: Dict[Tuple[str, str], Dict[str, Any]] = {}  # (種類, user_id) → 失敗時間、暫停到何時
_alerts: Dict[Tuple[str, str], Dict[str, Any]] = {}  # (提醒, 帳號名稱) → 發生時間


def paused(kind: str, user_id: str, source: str) -> bool:
    now = time.monotonic()
    with _lock:
        by_source = _sources.get((kind, user_id, source))
        by_account = _accounts.get((kind, user_id))
        return bool(
            (by_source and now < by_source["paused_until"]) or (by_account and now < by_account["paused_until"])
        )


def record_failure(kind: str, user_id: str, source: str, username: str) -> None:
    now = time.monotonic()
    with _lock:
        by_source = _sources.get((kind, user_id, source))
        if by_source is None or now - by_source["first_at"] >= config.MFA_ATTEMPT_PAUSE_SECONDS:
            by_source = _sources[(kind, user_id, source)] = {"count": 0, "first_at": now, "paused_until": 0.0}
        by_source["count"] += 1
        if by_source["count"] >= config.MFA_ATTEMPT_LIMIT:
            by_source.update(count=0, first_at=now, paused_until=now + config.MFA_ATTEMPT_PAUSE_SECONDS)

        limit = _ACCOUNT_LIMITS.get(kind)
        if limit is None:
            return
        by_account = _accounts.setdefault((kind, user_id), {"failures": deque(), "paused_until": 0.0})
        failures: Deque[float] = by_account["failures"]
        failures.append(now)
        while failures and now - failures[0] >= config.MFA_ACCOUNT_WINDOW_SECONDS:
            failures.popleft()
        if len(failures) >= limit:
            failures.clear()
            by_account["paused_until"] = now + config.MFA_ACCOUNT_WINDOW_SECONDS
            _alerts[(f"{kind}_paused", username)] = {"at": time.time()}


def record_success(kind: str, user_id: str, source: str) -> None:
    """只清除這個來源的次數；別人持續猜測的紀錄要留著。"""
    with _lock:
        _sources.pop((kind, user_id, source), None)


def add_alert(name: str, username: str) -> None:
    with _lock:
        _alerts[(name, username)] = {"at": time.time()}


def alerts(username: Optional[str] = None) -> List[Dict[str, Any]]:
    """username=None 時列出所有帳號的提醒。"""
    cutoff = time.time() - config.MFA_ALERT_SECONDS
    with _lock:
        return [
            {"name": name, "username": user, "at": alert["at"]}
            for (name, user), alert in sorted(_alerts.items())
            if alert["at"] >= cutoff and username in (None, user)
        ]


def cleanup() -> None:
    now = time.monotonic()
    with _lock:
        for key in [key for key, item in _sources.items()
                    if now >= item["paused_until"] and now - item["first_at"] >= config.MFA_ATTEMPT_PAUSE_SECONDS]:
            del _sources[key]
        for key in [key for key, item in _accounts.items() if now >= item["paused_until"] and (
                not item["failures"] or now - item["failures"][-1] >= config.MFA_ACCOUNT_WINDOW_SECONDS)]:
            del _accounts[key]
        for key in [key for key, item in _alerts.items() if time.time() - item["at"] >= config.MFA_ALERT_SECONDS]:
            del _alerts[key]


def clear() -> None:
    with _lock:
        _sources.clear()
        _accounts.clear()
        _alerts.clear()
