"""外網通道的共用狀態（後台頁面定時查詢）。"""

import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie

from app import config, tunnels, web

router = APIRouter()


@router.get(config.API_ADMIN_TUNNEL_STATUS_ROUTE, tags=["Tunnel"])
async def get_tunnel_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    # 頁面開著就會一直查詢，不能因此延長閒置期限
    web.require_auth(pb_session, touch=False)
    return await asyncio.get_running_loop().run_in_executor(None, tunnels.status)
