"""登入途中與設定途中的短效憑證；只存在記憶體，都綁定 user_id 與 auth_version。

- 登入憑證（pb_mfa Cookie）：密碼正確之後、登入完成之前使用，不是登入狀態，不能呼叫其他後台功能。
- 設定中的金鑰：已登入的帳號開啟或更換手機，尚未以驗證碼確認。
- 更換手機授權：用掉一組復原碼後取得，只能用來更換手機一次；最後一組復原碼用來登入時，才不會無法更換。
- 再次驗證（見 step_up）：某個登入在某個範圍 10 分鐘內免重複，以及下載一份敏感備份一次的授權。

核對驗證碼需要時間，這段期間憑證可能過期、被取消或被取代。所以憑證不是在請求開始時檢查一次就算數：
LoginPermit 與 EnrollmentPermit 交給 auth.edit_accounts()，在寫入的當下再確認並作廢。
標示「會等待」的函式不可在事件迴圈中直接呼叫。
"""

import secrets
import time
from typing import Any, Dict, NamedTuple, Optional, Tuple

from app import auth, config, mfa_codes

VERIFY = "code"            # 等待驗證碼或復原碼
SETUP_CODE = "setup_code"  # admin 尚未設定：等待設定授權碼
SETUP = "setup"            # 授權碼正確：只能完成首次設定
_LIFETIMES = {
    VERIFY: config.MFA_PENDING_SECONDS, SETUP_CODE: config.MFA_PENDING_SECONDS, SETUP: config.MFA_SETUP_SECONDS,
}


class MfaError(RuntimeError):
    """拒絕這次驗證；reason 供畫面選擇說明文字，訊息不含任何秘密。"""

    def __init__(self, reason: str, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status


class Ticket(NamedTuple):
    stage: str
    identity: auth.Identity
    expires_at: float
    secret: Optional[bytes] = None
    replaces: Optional[str] = None  # 用哪一張登入憑證換來的


# 新增一律用新的亂數當鍵或在 auth.revocations 內；撤銷與使用都在 auth.revocations 內
_logins: Dict[str, Ticket] = {}       # pb_mfa → 登入憑證
_enrollments: Dict[str, Ticket] = {}  # 登入 token → 設定中的金鑰
_grants: Dict[str, Ticket] = {}       # 登入 token → 更換手機授權
_step_ups: Dict[Tuple[str, str], Ticket] = {}  # (登入 token, 範圍) → 再次驗證；下載授權的範圍是備份 id


def _live(table: Dict[Any, Ticket], token: Any) -> Optional[Ticket]:
    ticket = table.get(token) if token else None
    if ticket is None or time.monotonic() >= ticket.expires_at or not auth.is_current(ticket.identity):
        return None
    return ticket


# ── 登入憑證 ────────────────────────────────────────────────

def start_login(stage: str, identity: auth.Identity, replaces: Optional[str] = None) -> str:
    token = secrets.token_urlsafe(32)
    secret = mfa_codes.new_totp_secret() if stage == SETUP else None
    _logins[token] = Ticket(stage, identity, time.monotonic() + _LIFETIMES[stage], secret, replaces)
    return token


def login(token: Optional[str], stage: Optional[str] = None) -> Optional[Ticket]:
    ticket = _live(_logins, token)
    return ticket if ticket and stage in (None, ticket.stage) else None


class LoginPermit(auth.Permit):
    """以登入憑證授權：提交時必須仍是同一張、沒有過期，成功後作廢。"""

    def __init__(self, token: Optional[str], stage: str) -> None:
        ticket = login(token, stage)
        if ticket is None:
            raise self._expired()
        self.token, self.ticket, self.identity = token, ticket, ticket.identity

    @staticmethod
    def _expired() -> MfaError:
        return MfaError("expired", "登入已逾時，請重新輸入密碼", 401)

    def check(self) -> None:
        if login(self.token) is not self.ticket:
            raise self._expired()

    def used(self) -> None:
        _logins.pop(self.token, None)


def cancel_login(token: Optional[str]) -> None:
    """放棄或取代登入憑證；剛用它換到、瀏覽器還沒收到的設定憑證或登入也一起刪除。會等待。"""
    if token:
        with auth.revocations:
            for name, ticket in list(_logins.items()):
                if token in (name, ticket.replaces):
                    _logins.pop(name, None)
            auth.destroy_session(token)


def drop_setups(identity: auth.Identity) -> None:
    """主機上產生了新的設定授權碼：以前的授權碼換來的設定憑證全部作廢。會等待。"""
    with auth.revocations:
        for token, ticket in list(_logins.items()):
            if ticket.stage == SETUP and ticket.identity == identity:
                _logins.pop(token, None)


# ── 設定中的金鑰與更換手機授權 ────────────────────────────────

def start_enrollment(permit: auth.SessionPermit) -> bytes:
    """會等待；登入已經失效時拒絕。"""
    secret = mfa_codes.new_totp_secret()
    ticket = Ticket(SETUP, permit.identity, time.monotonic() + config.MFA_ENROLLMENT_SECONDS, secret)
    auth.commit(permit, lambda: _enrollments.update({permit.token: ticket}))
    return secret


class EnrollmentPermit(auth.SessionPermit):
    """確認新手機：登入與這一次的設定都必須仍然有效；重新開始設定後，舊的 QR Code 不能完成。"""

    def __init__(self, token: Optional[str]) -> None:
        super().__init__(token)
        ticket = _live(_enrollments, token)
        if ticket is None or ticket.identity != self.identity:
            raise self._expired()
        self.ticket = ticket

    @staticmethod
    def _expired() -> MfaError:
        return MfaError("setup_expired", "設定已逾時，請重新開始", 409)

    def check(self) -> None:
        super().check()
        if _live(_enrollments, self.token) is not self.ticket:
            raise self._expired()

    def used(self) -> None:
        forget_session(self.token)


def grant_replacement(session: str, identity: auth.Identity) -> None:
    """只在 auth.commit() 的後續動作中呼叫：用掉復原碼與取得授權一起完成。"""
    _grants[session] = Ticket("grant", identity, time.monotonic() + config.MFA_RECOVERY_GRANT_SECONDS)


def can_replace(session: str, identity: auth.Identity) -> bool:
    ticket = _live(_grants, session)
    return ticket is not None and ticket.identity == identity


def forget_session(session: Optional[str]) -> None:
    with auth.revocations:
        _enrollments.pop(session, None)
        _grants.pop(session, None)
        for key in [key for key in list(_step_ups) if key[0] == session]:
            _step_ups.pop(key, None)


# ── 再次驗證 ────────────────────────────────────────────────

def grant_step_up(session: str, scope: str, identity: auth.Identity) -> None:
    """只在 auth.commit() 的後續動作中呼叫：用掉驗證碼與取得授權一起完成。期限固定，使用時不延長。"""
    _step_ups[(session, scope)] = Ticket(scope, identity, time.monotonic() + config.STEP_UP_SECONDS)


def step_up(session: Optional[str], scope: str, identity: auth.Identity) -> Optional[Ticket]:
    ticket = _live(_step_ups, (session, scope))
    return ticket if ticket and ticket.identity == identity else None


def _download_scope(job_id: str) -> str:
    return f"download:{job_id}"


def allow_download(session: str, job_id: str, identity: auth.Identity) -> None:
    """只在 auth.commit() 的後續動作中呼叫：這個登入可以下載這份備份一次。"""
    scope = _download_scope(job_id)
    _step_ups[(session, scope)] = Ticket(scope, identity, time.monotonic() + config.BACKUP_DOWNLOAD_GRANT_SECONDS)


def take_download(permit: auth.SessionPermit, job_id: str) -> bool:
    """用掉下載授權；同時送出兩個下載時只有一個成功。會等待。"""
    scope = _download_scope(job_id)
    with auth.revocations:
        permit.check()
        allowed = step_up(permit.token, scope, permit.identity) is not None
        _step_ups.pop((permit.token, scope), None)
    return allowed


def end_session(token: str) -> None:
    """登出：撤銷登入與它的設定途中資料。會等待。"""
    with auth.revocations:
        auth.destroy_session(token)
        forget_session(token)


def cleanup() -> None:
    now = time.monotonic()
    for table in (_logins, _enrollments, _grants, _step_ups):
        for token, ticket in list(table.items()):
            if now >= ticket.expires_at:
                with auth.revocations:
                    if table.get(token) is ticket:
                        del table[token]


def clear() -> None:
    _logins.clear()
    _enrollments.clear()
    _grants.clear()
    _step_ups.clear()
