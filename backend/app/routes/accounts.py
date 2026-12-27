"""登入、登出與帳號管理。"""

import asyncio
import hashlib
import hmac
import secrets
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import Response

from app import (
    app_state, auth, config, mfa_accounts, mfa_tickets, private_dir, rate_limits, realtime, request_security, schemas,
    step_up, web,
)

router = APIRouter()


@router.get("/api/auth/csrf", tags=["Auth"], include_in_schema=False)
async def csrf_token(request: Request, response: Response) -> Dict[str, str]:
    token = request_security.csrf_token(request)
    if token is None:
        cookie = secrets.token_urlsafe(config.CSRF_TOKEN_BYTES)
        response.set_cookie(
            config.CSRF_COOKIE_NAME, cookie, httponly=True, secure=config.SECURE_COOKIES,
            samesite="strict", max_age=config.SESSION_COOKIE_MAX_AGE_SECONDS,
        )
        token = hmac.new(request_security.csrf_key, f"anonymous:{cookie}".encode(), hashlib.sha256).hexdigest()
    response.headers["Cache-Control"] = "no-store"
    return {"token": token}


@router.post("/api/auth/login", tags=["Auth"], summary="管理員登入")
async def login(
    body: schemas.LoginRequest, http_request: Request, response: Response, pb_mfa: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    client_ip = request_security.get_client_ip(http_request)
    app_state.audit_note(actor=body.username)
    if not rate_limits.check_login_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="登入嘗試次數過多，請稍後再試")
    # 失敗鎖定以「帳號＋來源 IP」計算：別人猜錯 admin 密碼只會鎖住他自己的來源
    scope = f"ip:{rate_limits.rate_limit_key(client_ip)}"
    if auth.is_account_locked(body.username, scope):
        raise HTTPException(status_code=429, detail="登入嘗試次數過多，請稍後再試")
    loop = asyncio.get_running_loop()
    # 受保護資料夾不能使用時，帳號鎖不可信任：不論帳號有沒有開啟 MFA 都不能登入
    if problem := await loop.run_in_executor(None, mfa_accounts.storage_problem):
        raise private_dir.PrivateDirError(problem)
    # PBKDF2 為 CPU 密集，不可在事件迴圈內直接執行
    identity = await loop.run_in_executor(None, auth.authenticate, body.username, body.password, scope)
    if identity is None:
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
    account = auth.find_account(identity.username)
    if account is None or auth.identity_of(account) != identity:
        raise HTTPException(status_code=401, detail="帳號或密碼錯誤")
    await loop.run_in_executor(None, mfa_tickets.cancel_login, pb_mfa)  # 同一個瀏覽器重新登入，取代上一次
    if account.get("mfa") or identity.username == config.SUPER_ADMIN_USERNAME:
        stage = mfa_tickets.VERIFY if account.get("mfa") else mfa_tickets.SETUP_CODE
        web.set_login_ticket(response, mfa_tickets.start_login(stage, identity))
        app_state.audit_note(result="密碼正確，等待第二步")
        return {"message": "請繼續第二步", "mfa": stage}
    web.set_session_cookie(response, auth.create_session(identity))
    return {"message": "登入成功", "username": body.username}


@router.post("/api/auth/logout", tags=["Auth"], summary="管理員登出")
async def logout(response: Response, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    if pb_session:
        # 正在提交的變更會先完成：要等待，不可佔住事件迴圈
        await asyncio.get_running_loop().run_in_executor(None, mfa_tickets.end_session, pb_session)
        await realtime.manager.disconnect_session(pb_session)
    response.delete_cookie(key=config.SESSION_COOKIE_NAME)
    # 共用電腦上登出後，瀏覽器快取裡的照片縮圖也一併清掉（僅 HTTPS / localhost 生效）
    response.headers["Clear-Site-Data"] = '"cache"'
    response.headers["Cache-Control"] = "no-store"
    return {"message": "已登出"}


@router.get("/api/auth/me", tags=["Auth"], summary="取得目前登入帳號")
async def get_me(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    # 後台斷線重連時會在背景反覆查詢登入是否仍有效，不能因此延長閒置期限
    username = auth.validate_session(pb_session, touch=False)
    if not username:
        raise HTTPException(status_code=401, detail="尚未登入")
    return {"username": username}


async def _change(function: Callable[..., Tuple[bool, str]], *args: Any) -> Tuple[bool, str]:
    """改帳號要計算 PBKDF2 並等待檔案鎖，不可在事件迴圈內直接執行。"""
    return await asyncio.get_running_loop().run_in_executor(None, function, *args)


@router.get(f"{config.API_ADMIN_PREFIX}/accounts", tags=["Accounts"])
async def list_accounts(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_auth(pb_session)
    result: Dict[str, Any] = {
        "accounts": auth.get_accounts(),
        "current": username,
        "super_admin": config.SUPER_ADMIN_USERNAME,
    }
    if username == config.SUPER_ADMIN_USERNAME:  # 哪個帳號沒有開啟 MFA 是攻擊者想知道的資訊，只給 admin
        result["mfa_enabled"] = [name for name in result["accounts"] if mfa_accounts.is_enabled(name)]
    return result


@router.post(f"{config.API_ADMIN_PREFIX}/accounts", tags=["Accounts"])
async def add_account(
    request: schemas.AddAccountRequest, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.ACCOUNTS)),
) -> Dict[str, str]:
    # 只有 admin 能新增帳號：一般帳號被盜用時，不能藉此建立後門帳號
    web.require_super_admin(pb_session, "僅 admin 可新增帳號")
    app_state.audit_note(username=request.username)
    ok, msg = await _change(auth.add_account, request.username, request.password, permit)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


# 帳號名稱放在內容或查詢參數，不放在路徑：舊版建立的名稱可能含有斜線等符號，放在路徑會找不到
@router.put(f"{config.API_ADMIN_PREFIX}/accounts/password", tags=["Accounts"])
async def change_password(
    request: schemas.ChangePasswordRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, str]:
    operator = web.require_auth(pb_session)
    username = request.username
    app_state.audit_note(username=username)
    if operator != config.SUPER_ADMIN_USERNAME and operator != username:
        raise HTTPException(status_code=403, detail="只能修改自己的密碼")
    if problem := auth.new_password_problem(request.new_password):
        raise HTTPException(status_code=400, detail=problem)
    if auth.find_account(username) is None:
        raise HTTPException(status_code=400, detail="帳號不存在")
    permit = await verification.confirm(request.current_password, request.code)
    ok, msg = await _change(auth.change_password, username, request.new_password, permit)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await realtime.manager.disconnect_user(username)
    return {"message": msg}


@router.delete(f"{config.API_ADMIN_PREFIX}/accounts", tags=["Accounts"])
async def delete_account(
    username: str, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.ACCOUNTS)),
) -> Dict[str, str]:
    operator = web.require_auth(pb_session)
    app_state.audit_note(username=username)
    if operator != config.SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="僅 admin 可刪除帳號")
    if username == config.SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="無法刪除最高管理者帳號")
    ok, msg = await _change(auth.delete_account, username, permit)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await realtime.manager.disconnect_user(username)
    return {"message": msg}
