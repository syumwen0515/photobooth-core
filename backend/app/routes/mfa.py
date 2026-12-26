"""兩步驟驗證：登入第二步、admin 首次設定，以及登入後的開啟、更換、關閉與重設。"""

import asyncio
import functools
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import Response

from app import (
    app_state, auth, config, hash_queue, mfa_accounts, mfa_codes, mfa_limits, mfa_tickets, rate_limits, realtime,
    request_security, schemas, web,
)

router = APIRouter()
_LOGIN = f"{config.API_AUTH_PREFIX}/mfa"
_ADMIN = f"{config.API_ADMIN_PREFIX}/mfa"


async def _in_thread(function: Callable[..., Any], *args: Any) -> Any:
    return await asyncio.get_running_loop().run_in_executor(None, functools.partial(function, *args))


def _source(request: Request) -> str:
    return rate_limits.rate_limit_key(request_security.get_client_ip(request))


def _login_permit(pb_mfa: Optional[str], stage: str) -> mfa_tickets.LoginPermit:
    permit = mfa_tickets.LoginPermit(pb_mfa, stage)
    app_state.audit_note(actor=permit.identity.username)
    return permit


def _setup_payload(secret: bytes, username: str) -> Dict[str, str]:
    return {"secret": mfa_codes.secret_text(secret), "uri": mfa_codes.otpauth_uri(secret, username)}


# ── 登入 ────────────────────────────────────────────────────

@router.get(f"{_LOGIN}/stage", tags=["Auth"], summary="登入進行到哪一步（重新整理登入頁時使用）")
async def get_login_stage(pb_mfa: Optional[str] = Cookie(default=None)) -> Dict[str, Optional[str]]:
    ticket = mfa_tickets.login(pb_mfa)
    return {"stage": ticket.stage if ticket else None}


@router.post(f"{_LOGIN}/verify", tags=["Auth"], summary="以驗證碼或復原碼完成登入")
async def verify_login(
    body: schemas.SecondFactorRequest, request: Request, response: Response, pb_mfa: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    permit = _login_permit(pb_mfa, mfa_tickets.VERIFY)
    identity = permit.identity

    def sign_in() -> str:
        token = auth.create_session(identity, replaces=pb_mfa)
        if not body.code:
            # 用掉的可能是最後一組復原碼：留一次更換手機的機會，否則登入後反而沒有第二步可用
            mfa_tickets.grant_replacement(token, identity)
        return token

    used_recovery, token = await _check_second_factor(permit, body, _source(request), sign_in)
    web.set_session_cookie(response, token)
    return {"message": "登入成功", "username": identity.username, "used_recovery_code": used_recovery}


@router.post(f"{_LOGIN}/cancel", tags=["Auth"], summary="放棄登入，回到輸入密碼")
async def cancel_login(response: Response, pb_mfa: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    await _in_thread(mfa_tickets.cancel_login, pb_mfa)
    response.delete_cookie(config.MFA_COOKIE_NAME)
    return {"message": "已取消"}


@router.post(f"{_LOGIN}/setup-code", tags=["Auth"], summary="admin 首次設定：輸入主機上產生的設定授權碼")
async def verify_setup_code(
    body: schemas.CodeRequest, request: Request, response: Response, pb_mfa: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    permit = _login_permit(pb_mfa, mfa_tickets.SETUP_CODE)
    source = _source(request)
    mfa_accounts.check_setup_attempt(permit.identity, body.code, source)
    next_ticket = functools.partial(mfa_tickets.start_login, mfa_tickets.SETUP, permit.identity, pb_mfa)
    web.set_login_ticket(response, await hash_queue.run(
        mfa_accounts.use_setup_code, permit.identity, body.code, source, permit, next_ticket,
    ))
    return {"message": "設定授權碼正確"}


@router.post(f"{_LOGIN}/setup", tags=["Auth"], summary="admin 首次設定：取得 QR Code 內容")
async def load_login_setup(pb_mfa: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    ticket = _login_permit(pb_mfa, mfa_tickets.SETUP).ticket
    return _setup_payload(ticket.secret, ticket.identity.username)


@router.post(f"{_LOGIN}/setup/confirm", tags=["Auth"], summary="admin 首次設定：以手機上的驗證碼確認")
async def confirm_login_setup(
    body: schemas.CodeRequest, response: Response, pb_mfa: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    permit = _login_permit(pb_mfa, mfa_tickets.SETUP)
    token, codes = await hash_queue.run(mfa_accounts.enable, permit.identity, permit.ticket.secret, body.code, permit)
    web.set_session_cookie(response, token)
    return {"message": "兩步驟驗證已開啟", "username": permit.identity.username, "recovery_codes": codes}


# ── 登入後的管理 ─────────────────────────────────────────────

def _provided_recovery(body: schemas.SecondFactorRequest) -> bool:
    if not body.code and not body.recovery_code:
        raise HTTPException(status_code=400, detail="請輸入驗證碼或復原碼")
    return not body.code


async def _check_second_factor(
    permit: auth.Permit, body: schemas.SecondFactorRequest, source: str, then: Callable[[], Any] = lambda: None,
) -> Tuple[bool, Any]:
    """核對並用掉驗證碼或復原碼；回傳是否使用了復原碼，以及 then() 的結果。"""
    identity = permit.identity
    recovery = _provided_recovery(body)
    app_state.audit_note(method="復原碼" if recovery else "驗證碼")
    if recovery:
        mfa_accounts.check_recovery_attempt(identity, body.recovery_code, source)
        return True, await hash_queue.run(
            mfa_accounts.use_recovery_code, identity, body.recovery_code, source, permit, then,
        )
    return False, await _in_thread(mfa_accounts.verify_totp, identity, body.code, source, permit, then)


async def _confirm_operator(
    pb_session: Optional[str], body: schemas.MfaConfirmRequest, request: Request,
) -> auth.SessionPermit:
    """關閉、重設與重新產生復原碼：密碼加上第二步，缺一不可。"""
    username = web.require_auth(pb_session)
    permit = auth.SessionPermit(pb_session)
    if mfa_accounts.is_enabled(username):
        _provided_recovery(body)  # 缺少第二步時先拒絕，不必先核對密碼
    await web.confirm_password(username, body.password)
    await _check_second_factor(permit, body, _source(request))
    return permit


@router.get(_ADMIN, tags=["Accounts"], summary="自己的兩步驟驗證狀態與安全提醒")
async def get_mfa_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_auth(pb_session, touch=False)
    is_admin = username == config.SUPER_ADMIN_USERNAME
    enabled = mfa_accounts.is_enabled(username)
    return {
        "enabled": enabled,
        "required": is_admin,
        "recovery_codes_left": mfa_accounts.recovery_codes_left(username),
        "low_recovery_codes": enabled and mfa_accounts.recovery_codes_left(username) <= config.MFA_LOW_RECOVERY_CODES,
        "can_replace_without_code": mfa_tickets.can_replace(pb_session, auth.session_identity(pb_session)),
        "alerts": mfa_limits.alerts(None if is_admin else username),
        "key_unavailable": bool(await _in_thread(mfa_accounts.key_problem)),
    }


@router.post(f"{_ADMIN}/enroll", tags=["Accounts"], summary="開啟或更換手機：取得 QR Code 內容")
async def start_enrollment(
    body: schemas.MfaConfirmRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_auth(pb_session)
    permit = auth.SessionPermit(pb_session)
    identity = permit.identity
    needs_code = mfa_accounts.is_enabled(identity.username) and not mfa_tickets.can_replace(pb_session, identity)
    if needs_code:
        _provided_recovery(body)
    await web.confirm_password(identity.username, body.password)
    if needs_code:
        def allow_retry() -> None:
            if not body.code:  # 中途放棄再重來時，不必再用掉一組復原碼
                mfa_tickets.grant_replacement(pb_session, identity)

        await _check_second_factor(permit, body, _source(request), allow_retry)
    return _setup_payload(await _in_thread(mfa_tickets.start_enrollment, permit), identity.username)


@router.post(f"{_ADMIN}/enroll/confirm", tags=["Accounts"], summary="開啟或更換手機：以新手機的驗證碼確認")
async def confirm_enrollment(
    body: schemas.CodeRequest, response: Response, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = web.require_auth(pb_session)
    permit = mfa_tickets.EnrollmentPermit(pb_session)
    token, codes = await hash_queue.run(mfa_accounts.enable, permit.identity, permit.ticket.secret, body.code, permit)
    await realtime.manager.disconnect_user(username)
    web.set_session_cookie(response, token)
    return {"message": "兩步驟驗證已設定", "recovery_codes": codes}


@router.post(f"{_ADMIN}/recovery-codes", tags=["Accounts"], summary="重新產生復原碼（舊的全部失效）")
async def regenerate_recovery_codes(
    body: schemas.MfaConfirmRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    permit = await _confirm_operator(pb_session, body, request)
    return {"recovery_codes": await hash_queue.run(mfa_accounts.regenerate_recovery_codes, permit.identity, permit)}


@router.post(f"{_ADMIN}/disable", tags=["Accounts"], summary="關閉自己的兩步驟驗證（admin 不能關閉）")
async def disable_mfa(
    body: schemas.MfaConfirmRequest, request: Request, response: Response, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    if web.require_auth(pb_session) == config.SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="admin 必須使用兩步驟驗證，只能更換手機")
    permit = await _confirm_operator(pb_session, body, request)
    await _in_thread(mfa_accounts.disable, permit.identity, permit)
    await realtime.manager.disconnect_user(permit.identity.username)
    response.delete_cookie(config.SESSION_COOKIE_NAME)
    return {"message": "兩步驟驗證已關閉，請重新登入"}


@router.post(f"{_ADMIN}/reset", tags=["Accounts"], summary="重設子帳號的兩步驟驗證（僅 admin）")
async def reset_mfa(
    body: schemas.MfaResetRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_super_admin(pb_session, "僅 admin 可重設兩步驟驗證")
    app_state.audit_note(username=body.username)
    if body.username == config.SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="admin 只能更換手機，或在主機上以指令重設")
    if auth.find_account(body.username) is None:
        raise HTTPException(status_code=404, detail="帳號不存在")
    if not mfa_accounts.is_enabled(body.username):
        raise HTTPException(status_code=409, detail="這個帳號沒有開啟兩步驟驗證")
    permit = await _confirm_operator(pb_session, body, request)
    await _in_thread(mfa_accounts.reset, body.username, permit)
    await realtime.manager.disconnect_user(body.username)
    return {"message": f"已重設 {body.username} 的兩步驟驗證"}
