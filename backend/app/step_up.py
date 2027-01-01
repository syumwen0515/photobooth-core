"""高風險操作的再次驗證（Step-up）：密碼，加上還沒用過的手機驗證碼。

- 每次驗證：路由接上 every_time，每個請求都要附上密碼與新的驗證碼，通過後只能用在這一個請求。
  只接上不算驗證過：confirm() 成功才會交出 ConfirmedPermit，沒有它就不能寫入，route_security 也不會送出成功的回應。
- 範圍驗證：路由接上 within(範圍)。通過一次後 10 分鐘內，同一個登入在同一個範圍不必再驗證；操作不會延長期限。

通過的紀錄只存在伺服器記憶體（mfa_tickets），不發給瀏覽器，也不採信請求中自稱已驗證的欄位。
沒有開啟兩步驟驗證的子帳號只需要密碼。再次驗證不會增加帳號原本沒有的權限：身分由 route_security 與路由另外檢查。

使用者可能在核對密碼的期間登出或被撤銷，所以每個寫入都要帶著這裡回傳的 permit，在提交的當下再確認一次。
"""

import asyncio
import functools
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import Cookie, HTTPException, Request

from app import app_state, auth, config, hash_queue, mfa_accounts, mfa_tickets, rate_limits, request_security, schemas, web

ACCOUNTS = "accounts"        # 新增與刪除帳號
CONNECTIONS = "connections"  # ngrok、Cloudflare、LINE 與防護參數
REISSUE = "reissue"          # 為目前可以取件的照片補發取件碼；不含重新開放
EXTEND = "pickup-extend"     # 延長還沒過期的取件期限；和補發分開，通過其中一個不能用在另一個


class StepUpRequired(mfa_tickets.MfaError):
    """還沒有再次驗證；scope 是要通過的範圍，None 代表這個請求本身就要附上密碼與驗證碼。"""

    def __init__(self, scope: Optional[str] = None) -> None:
        super().__init__("step_up_required", "這個操作需要再次驗證，請輸入密碼與新的驗證碼")
        self.scope = scope


def source_of(request: Request) -> str:
    return rate_limits.rate_limit_key(request_security.get_client_ip(request))


async def in_thread(function: Callable[..., Any], *args: Any) -> Any:
    return await asyncio.get_running_loop().run_in_executor(None, functools.partial(function, *args))


# ── 第二步 ──────────────────────────────────────────────────

def provided_recovery(body: schemas.SecondFactorRequest) -> bool:
    if not body.code and not body.recovery_code:
        raise HTTPException(status_code=400, detail="請輸入驗證碼或復原碼")
    return not body.code


async def check_second_factor(
    permit: auth.Permit, body: schemas.SecondFactorRequest, source: str, then: Callable[[], Any] = lambda: None,
) -> Tuple[bool, Any]:
    """核對並用掉驗證碼或復原碼；回傳是否使用了復原碼，以及 then() 的結果。"""
    identity = permit.identity
    recovery = provided_recovery(body)
    app_state.audit_note(method="復原碼" if recovery else "驗證碼")
    if recovery:
        mfa_accounts.check_recovery_attempt(identity, body.recovery_code, source)
        return True, await hash_queue.run(
            mfa_accounts.use_recovery_code, identity, body.recovery_code, source, permit, then,
        )
    return False, await in_thread(mfa_accounts.verify_totp, identity, body.code, source, permit, then)


# ── 每次驗證 ────────────────────────────────────────────────

class ConfirmedPermit(auth.SessionPermit):
    """這個請求已通過再次驗證；只由 Confirmation 在驗證成功後建立。提交時仍要確認登入沒有被撤銷。"""

    def __init__(self, permit: auth.SessionPermit) -> None:  # 沿用驗證當時的身分，不重新讀取
        self.token, self.identity = permit.token, permit.identity


class Confirmation:
    """一個請求的再次驗證。身分在請求開始時就固定；confirm() 通過後回傳的 permit 才能用來寫入。"""

    def __init__(self, permit: auth.SessionPermit, source: str) -> None:
        self._login = permit
        self._source = source
        self.confirmed = False

    @property
    def token(self) -> str:
        return self._login.token

    @property
    def identity(self) -> auth.Identity:
        return self._login.identity

    def _passed(self) -> ConfirmedPermit:
        self.confirmed = True
        return ConfirmedPermit(self._login)

    async def confirm(
        self, password: Optional[str], code: str = "", then: Callable[[], Any] = lambda: None,
    ) -> ConfirmedPermit:
        """核對密碼與新的驗證碼。then 與「用掉驗證碼」一起完成。

        驗證碼只能用一次，所以能事先檢查的內容（欄位、狀態）要在呼叫之前檢查完。
        """
        username = self.identity.username
        needs_code = mfa_accounts.is_enabled(username)
        if not needs_code and username == config.SUPER_ADMIN_USERNAME:
            # admin 沒有完成設定時無法登入，正常不會到這裡；不可退回只靠密碼
            raise mfa_tickets.MfaError("not_enabled", "admin 必須先開啟兩步驟驗證")
        if password and needs_code and not code:
            raise StepUpRequired()  # 缺少第二步時先拒絕，不必先核對密碼
        await web.confirm_password(username, password)
        if needs_code:
            await check_second_factor(self._login, schemas.SecondFactorRequest(code=code), self._source, then)
        else:
            await in_thread(auth.commit, self._login, lambda: None, then)
        return self._passed()

    async def confirm_or_recover(self, body: schemas.MfaConfirmRequest) -> ConfirmedPermit:
        """關閉、重設與重新產生復原碼：遺失手機時可改用復原碼。"""
        username = self.identity.username
        if mfa_accounts.is_enabled(username):
            provided_recovery(body)
        await web.confirm_password(username, body.password)
        await check_second_factor(self._login, body, self._source)
        return self._passed()

    async def confirm_enrollment(self, body: schemas.MfaConfirmRequest) -> ConfirmedPermit:
        """開啟或更換手機：還沒開啟，或剛用復原碼取得更換授權時，只需要密碼。"""
        needs_code = mfa_accounts.is_enabled(self.identity.username) and not mfa_tickets.can_replace(self.token, self.identity)
        if needs_code:
            provided_recovery(body)
        await web.confirm_password(self.identity.username, body.password)
        if needs_code:
            def allow_retry() -> None:
                if not body.code:  # 中途放棄再重來時，不必再用掉一組復原碼
                    mfa_tickets.grant_replacement(self.token, self.identity)

            await check_second_factor(self._login, body, self._source, allow_retry)
        return self._passed()


async def every_time(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Confirmation:
    confirmation = Confirmation(auth.SessionPermit(pb_session), source_of(request))
    request.state.confirmation = confirmation  # 送出回應前由 route_security 核對
    return confirmation


# ── 10 分鐘內免重複 ──────────────────────────────────────────

class ScopePermit(auth.SessionPermit):
    """已通過這個範圍的再次驗證。提交時必須仍是同一次驗證，而且沒有過期。"""

    def __init__(self, token: Optional[str], scope: str) -> None:
        super().__init__(token)
        self.scope = scope
        self.grant = mfa_tickets.step_up(token, scope, self.identity)
        if self.grant is None:
            raise StepUpRequired(scope)

    def check(self) -> None:
        super().check()
        if mfa_tickets.step_up(self.token, self.scope, self.identity) is not self.grant:
            raise StepUpRequired(self.scope)


def _scope_dependency(scope: str) -> Callable[..., Any]:
    async def scope_permit(pb_session: Optional[str] = Cookie(default=None)) -> ScopePermit:
        return ScopePermit(pb_session, scope)
    return scope_permit


_SCOPE_DEPENDENCIES: Dict[str, Callable[..., Any]] = {
    scope: _scope_dependency(scope) for scope in (ACCOUNTS, CONNECTIONS, REISSUE, EXTEND)
}


def within(scope: str) -> Callable[..., Any]:
    return _SCOPE_DEPENDENCIES[scope]
