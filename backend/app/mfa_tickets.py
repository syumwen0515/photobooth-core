"""登入途中與設定途中的短效憑證；只存在記憶體，都綁定 user_id 與 auth_version。

- 登入憑證（pb_mfa Cookie）：密碼正確之後、登入完成之前使用，不是登入狀態，不能呼叫其他後台功能。
- 設定中的金鑰：已登入的帳號開啟或更換手機，尚未以驗證碼確認。
- 更換手機授權：用掉一組復原碼後取得，只能用來更換手機一次；最後一組復原碼用來登入時，才不會無法更換。
"""

import secrets
import threading
import time
from typing import Dict, NamedTuple, Optional

from app import auth, config, mfa_codes

VERIFY = "code"            # 等待驗證碼或復原碼
SETUP_CODE = "setup_code"  # admin 尚未設定：等待設定授權碼
SETUP = "setup"            # 授權碼正確：只能完成首次設定
_LIFETIMES = {
    VERIFY: config.MFA_PENDING_SECONDS, SETUP_CODE: config.MFA_PENDING_SECONDS, SETUP: config.MFA_SETUP_SECONDS,
}


class Ticket(NamedTuple):
    stage: str
    identity: auth.Identity
    expires_at: float
    secret: Optional[bytes] = None


_lock = threading.Lock()
_logins: Dict[str, Ticket] = {}       # pb_mfa → 登入憑證
_enrollments: Dict[str, Ticket] = {}  # 登入 token → 設定中的金鑰
_grants: Dict[str, Ticket] = {}       # 登入 token → 更換手機授權


def _live(table: Dict[str, Ticket], token: Optional[str]) -> Optional[Ticket]:
    if not token:
        return None
    ticket = table.get(token)
    if ticket is None:
        return None
    if time.monotonic() >= ticket.expires_at or not auth.is_current(ticket.identity):
        with _lock:
            table.pop(token, None)
        return None
    return ticket


def _put(table: Dict[str, Ticket], token: str, ticket: Ticket) -> None:
    with _lock:
        table[token] = ticket


def start_login(stage: str, identity: auth.Identity) -> str:
    token = secrets.token_urlsafe(32)
    secret = mfa_codes.new_totp_secret() if stage == SETUP else None
    _put(_logins, token, Ticket(stage, identity, time.monotonic() + _LIFETIMES[stage], secret))
    return token


def login(token: Optional[str], stage: Optional[str] = None) -> Optional[Ticket]:
    ticket = _live(_logins, token)
    return ticket if ticket and stage in (None, ticket.stage) else None


def finish_login(token: Optional[str]) -> bool:
    """用掉登入憑證；同一張同時使用兩次時只有一次成功。"""
    with _lock:
        return _logins.pop(token, None) is not None


def start_enrollment(session: str, identity: auth.Identity) -> bytes:
    secret = mfa_codes.new_totp_secret()
    _put(_enrollments, session, Ticket(SETUP, identity, time.monotonic() + config.MFA_ENROLLMENT_SECONDS, secret))
    return secret


def enrollment(session: str) -> Optional[Ticket]:
    return _live(_enrollments, session)


def grant_replacement(session: str, identity: auth.Identity) -> None:
    _put(_grants, session, Ticket("grant", identity, time.monotonic() + config.MFA_RECOVERY_GRANT_SECONDS))


def can_replace(session: str, identity: auth.Identity) -> bool:
    ticket = _live(_grants, session)
    return ticket is not None and ticket.identity == identity


def forget_session(session: Optional[str]) -> None:
    with _lock:
        _enrollments.pop(session, None)
        _grants.pop(session, None)


def cleanup() -> None:
    now = time.monotonic()
    with _lock:
        for table in (_logins, _enrollments, _grants):
            for token in [token for token, ticket in table.items() if now >= ticket.expires_at]:
                del table[token]


def clear() -> None:
    with _lock:
        _logins.clear()
        _enrollments.clear()
        _grants.clear()
