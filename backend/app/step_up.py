"""高風險操作的再次驗證（Step-up）：密碼，加上還沒用過的手機驗證碼。

- 每次驗證：路由接上 every_time，每個請求都要附上密碼與新的驗證碼，通過後只能用在這一個請求。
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

class Confirmation:
    """一個請求的再次驗證。permit 在請求開始時取得，confirm() 通過後才能用來寫入。"""

    def __init__(self, permit: auth.SessionPermit, source: str) -> None:
        self.permit = permit
        self._source = source

    async def confirm(
        self, password: Optional[str], code: str = "", then: Callable[[], Any] = lambda: None,
    ) -> auth.SessionPermit:
        """核對密碼與新的驗證碼。then 與「用掉驗證碼」一起完成。

        驗證碼只能用一次，所以能事先檢查的內容（欄位、狀態）要在呼叫之前檢查完。
        """
        username = self.permit.identity.username
        needs_code = mfa_accounts.is_enabled(username)
        if not needs_code and username == config.SUPER_ADMIN_USERNAME:
            # admin 沒有完成設定時無法登入，正常不會到這裡；不可退回只靠密碼
            raise mfa_tickets.MfaError("not_enabled", "admin 必須先開啟兩步驟驗證")
        if password and needs_code and not code:
            raise StepUpRequired()  # 缺少第二步時先拒絕，不必先核對密碼
        await web.confirm_password(username, password)
        if needs_code:
            await check_second_factor(self.permit, schemas.SecondFactorRequest(code=code), self._source, then)
        else:
            await in_thread(auth.commit, self.permit, lambda: None, then)
        return self.permit

    async def confirm_or_recover(self, body: schemas.MfaConfirmRequest) -> auth.SessionPermit:
        """關閉、重設與重新產生復原碼：遺失手機時可改用復原碼。"""
        username = self.permit.identity.username
        if mfa_accounts.is_enabled(username):
            provided_recovery(body)
        await web.confirm_password(username, body.password)
        await self.second_factor(body)
        return self.permit

    async def second_factor(self, body: schemas.SecondFactorRequest, then: Callable[[], Any] = lambda: None) -> None:
        await check_second_factor(self.permit, body, self._source, then)


async def every_time(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Confirmation:
    return Confirmation(auth.SessionPermit(pb_session), source_of(request))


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
    scope: _scope_dependency(scope) for scope in (ACCOUNTS, CONNECTIONS)
}


def within(scope: str) -> Callable[..., Any]:
    return _SCOPE_DEPENDENCIES[scope]
