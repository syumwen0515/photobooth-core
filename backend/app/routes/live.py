"""後台即時推播的 WebSocket 端點。"""

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from websockets.exceptions import ConnectionClosedError

from app import app_state, auth, config, realtime, request_security

logger = logging.getLogger(__name__)
router = APIRouter()


@router.websocket(config.WS_PHOTO_ROUTE)
async def websocket_endpoint(websocket: WebSocket) -> None:
    if not request_security.admin_ip_allowed(websocket) or not request_security.origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    if app_state.maintenance_active:
        await websocket.close(code=config.WS_CLOSE_TRY_AGAIN_LATER)
        return
    pb_session = websocket.cookies.get(config.SESSION_COOKIE_NAME)
    username = auth.validate_session(pb_session, touch=False)
    if not username:
        await websocket.close(code=1008)  # Policy Violation
        return
    await realtime.manager.connect(websocket, username, pb_session)
    try:
        while True:
            remaining = auth.session_remaining_seconds(pb_session)
            if remaining <= 0:
                await realtime.manager.disconnect_session(pb_session)
                break
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=remaining)
            except asyncio.TimeoutError:
                continue
    except (WebSocketDisconnect, ConnectionClosedError):
        pass
    except Exception as e:
        logger.error(f"❌ WebSocket 處理失敗: {e}")
    finally:
        realtime.manager.disconnect(websocket)
