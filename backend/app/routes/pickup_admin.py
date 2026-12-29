"""取件授權的狀態，以及管理員的確認：開放暫停中的取件、第一次升級、重新指定收件政策、被換掉的照片。

這些確認都會讓取件變成可以使用，所以只有 admin 能做，每次都要密碼與新的驗證碼。
"""

import asyncio
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request

from app import app_state, auth, config, errors, intake_gate, pickup_access, pickup_codes, realtime, schemas, step_up, storage_jobs, web

router = APIRouter()


@router.get(f"{config.API_ADMIN_PICKUP_ROUTE}/status", tags=["Pickup"])
async def get_pickup_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    # 頁面開著就會一直查詢，不能因此延長閒置期限
    web.require_auth(pb_session, touch=False)
    return await asyncio.get_running_loop().run_in_executor(None, pickup_access.status)


def _check(check: Callable[..., Any], *args: Any) -> None:
    """不能執行時先說明，不用掉驗證碼；真正執行時會再檢查一次。"""
    try:
        check(*args)
    except pickup_access.ChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _confirmed(request: Request, permit: auth.Permit, change: Callable[..., Any], *args: Any) -> Any:
    """提交點：登入仍有效、沒有剛開始的備份、還原或重置，才開始寫入。開始之後，請求取消或登出都會做完。"""
    async def commit() -> Any:
        async with intake_gate.working():
            async with web.sensitive_change(permit):
                storage_jobs.refuse_started_job(request)
                writing = asyncio.get_running_loop().run_in_executor(None, change, *args)
            result = await writing
            # 確定執行了才停止備份：沒有執行（409）時不可白白停掉。這裡不刪除照片，備份不會讀到一半不見的檔案
            storage_jobs.stop_confirmed_backup(request)
            return result

    storage_jobs.refuse_started_job(request)
    try:
        result = await asyncio.shield(asyncio.get_running_loop().create_task(commit()))
    except pickup_access.ChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=errors.public_error(exc)) from exc
    await realtime.manager.broadcast({"type": config.WS_MESSAGE_TYPE_PICKUP_CHANGED})
    return result


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/open", tags=["Pickup"])
async def open_held_pickups(
    body: schemas.PickupOpenRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """開放暫停中的取件；已撤銷、已過期與等待確認的照片不受影響。"""
    web.require_super_admin(pb_session, "僅 admin 可開放暫停中的取件")
    _check(pickup_access.check_open, body.filenames, body.token)
    permit = await verification.confirm(body.password, body.code)
    opened = await _confirmed(request, permit, pickup_access.open_held, body.filenames, body.token)
    app_state.audit_note(count=opened)
    return {"opened": opened}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/upgrade", tags=["Pickup"])
async def confirm_upgrade(
    body: schemas.PickupUpgradeRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """沒有授權紀錄的既有照片：確認是第一次升級，原本的取件碼照舊使用。"""
    web.require_super_admin(pb_session, "僅 admin 可確認第一次升級")
    _check(pickup_access.check_upgrade, body.token)
    permit = await verification.confirm(body.password, body.code)
    opened = await _confirmed(request, permit, pickup_access.confirm_upgrade, body.token)
    app_state.audit_note(count=opened)
    return {"opened": opened}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/intake", tags=["Pickup"])
async def set_intake_policy(
    body: schemas.PickupIntakeRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """無法確認收件政策時重新指定；只影響之後收到的照片。"""
    web.require_super_admin(pb_session, "僅 admin 可重新指定收件政策")
    app_state.audit_note(policy=body.policy)
    _check(pickup_access.check_intake)
    permit = await verification.confirm(body.password, body.code)
    await _confirmed(request, permit, pickup_access.set_unlimited_intake)
    return {"policy": body.policy}


@router.post(f"{config.API_ADMIN_PICKUP_ROUTE}/replacement", tags=["Pickup"])
async def confirm_replacement(
    body: schemas.PickupReplacementRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """檔案被外部程式換掉的照片：確認是原照片的修正版（沿用取件碼），或另一張照片（原取件碼失效，建立新的）。"""
    web.require_super_admin(pb_session, "僅 admin 可確認被換掉的照片")
    _check(pickup_access.check_changed, body.filename, body.revision)
    app_state.audit_note(filename=body.filename, kind="原照片的修正版" if body.same else "另一張照片")
    permit = await verification.confirm(body.password, body.code)
    change = pickup_access.keep_changed_photo if body.same else pickup_codes.replace_changed
    await _confirmed(request, permit, change, body.filename, body.revision)
    return {"filename": body.filename, "same": body.same}
