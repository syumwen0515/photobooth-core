"""外網通道的共用狀態（後台頁面定時查詢）。"""

import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request

from app import app_state, config, connection_settings, private_dir, schemas, step_up, tunnels, web

router = APIRouter()


@router.get(config.API_ADMIN_TUNNEL_STATUS_ROUTE, tags=["Tunnel"])
async def get_tunnel_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    # 頁面開著就會一直查詢，不能因此延長閒置期限
    web.require_auth(pb_session, touch=False)
    return await asyncio.get_running_loop().run_in_executor(None, tunnels.status)


@router.post(config.API_ADMIN_TUNNEL_EVENT_ROUTE, tags=["Tunnel"])
async def open_event_mode(
    request: schemas.EventModeRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """開啟或延長：期限從現在重新起算。每次都要密碼與新的驗證碼，不沿用 10 分鐘內的再次驗證。"""
    web.require_super_admin(pb_session, "僅 admin 可開啟或延長活動模式")
    try:
        approval = tunnels.require_event_mode_available()  # 不能開啟時先說明，不用掉驗證碼
        permit = await verification.confirm(request.password, request.code)
        async with web.sensitive_change(permit):
            extended = tunnels.open_event_mode(request.minutes, approval)
    except tunnels.TunnelError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    app_state.audit_note(change="延長" if extended else "開啟", minutes=request.minutes)
    return {"extended": extended, "minutes": request.minutes}


@router.delete(config.API_ADMIN_TUNNEL_EVENT_ROUTE, tags=["Tunnel"])
async def end_event_mode(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    """提早回到安全模式只會收緊，和停止通道一樣不需要再次驗證。執行中的通道不中斷。"""
    web.require_super_admin(pb_session, "僅 admin 可結束活動模式")
    try:
        await asyncio.get_running_loop().run_in_executor(None, tunnels.end_event_mode)
    except tunnels.TunnelError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    return {"mode": tunnels.SAFE}


@router.post(config.API_ADMIN_TUNNEL_EXCEPTION_ROUTE, tags=["Tunnel"])
async def start_by_exception(
    request: schemas.TunnelExceptionStartRequest, http_request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """舊程序認不出來或屬於另一份安裝時，admin 確認可能同時有多個通道後啟動。只適用這一次與畫面上看到的狀態。"""
    web.require_super_admin(pb_session, "僅 admin 可例外啟動對外通道")
    kinds = tunnels.leftover_kinds()
    app_state.audit_note(provider=tunnels.LABELS[request.provider], unidentified=kinds["unidentified"], foreign=kinds["foreign"])
    try:
        tunnels.require_exception_start(request.leftover_state)  # 不能啟動時先說明，不用掉驗證碼
        permit = await verification.confirm(request.password, request.code)
        public_url = await asyncio.get_running_loop().run_in_executor(
            None, tunnels.start, request.provider, connection_settings.server_port(http_request), permit, request.leftover_state)
    except tunnels.TunnelError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    return {"active": True, "public_url": public_url}


@router.post(config.API_ADMIN_TUNNEL_LEFTOVER_ROUTE, tags=["Tunnel"])
async def dismiss_leftovers(
    request: schemas.LeftoverConfirmRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """admin 在主機上確認過之後解除警告；只刪除紀錄，不結束任何程序。"""
    web.require_super_admin(pb_session, "僅 admin 可解除舊通道程序的警告")
    kinds = tunnels.leftover_kinds()
    app_state.audit_note(unidentified=kinds["unidentified"], foreign=kinds["foreign"])
    try:
        tunnels.require_leftover_state(request.leftover_state)
        permit = await verification.confirm(request.password, request.code)
        saved = await asyncio.get_running_loop().run_in_executor(None, tunnels.dismiss_leftovers, request.leftover_state, permit)
    except tunnels.TunnelError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    app_state.audit_note(record="已寫入磁碟" if saved else "無法寫入磁碟")
    return {"saved": saved}


@router.post(config.API_ADMIN_TUNNEL_NOTICE_ROUTE, tags=["Tunnel"])
async def dismiss_policy_notice(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可確認這項提醒")
    try:
        await asyncio.get_running_loop().run_in_executor(None, tunnels.dismiss_notice)
    except private_dir.PrivateDirError as e:
        raise HTTPException(status_code=500, detail=f"無法記住這項確認：{e}")
    return {"policy_notice": False}
