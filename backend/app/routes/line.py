"""LINE BOT 設定與 Webhook。"""

import asyncio
import functools
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import Response

from app import config, connection_settings, line_bot, schemas, web

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(f"{config.API_ADMIN_PREFIX}/line/config", tags=["LINE"])
async def get_line_config(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    configured = line_bot.is_configured()
    base = connection_settings.get_public_base_url()
    webhook_url = f"{base}/api/line/webhook" if base else ""
    return {"configured": configured, "webhook_url": webhook_url}


@router.post(f"{config.API_ADMIN_PREFIX}/line/config", tags=["LINE"])
async def save_line_config(request: schemas.LineConfigRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_super_admin(pb_session, "僅 admin 可修改 LINE BOT 設定")
    if not request.channel_secret or not request.channel_access_token:
        raise HTTPException(status_code=400, detail="Channel Secret 與 Access Token 不得為空")
    try:
        connection_settings.save_line_config(request.channel_secret, request.channel_access_token)
        connection_settings.init_line_bot({"channel_secret": request.channel_secret, "channel_access_token": request.channel_access_token})
        return {"message": "LINE BOT 設定已儲存並套用"}
    except Exception as e:
        logger.error(f"LINE BOT 設定儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="LINE BOT 設定失敗，請檢查憑證是否正確")


@router.post("/api/line/webhook", tags=["LINE"])
async def line_webhook(request: Request) -> Response:
    signature = request.headers.get("X-Line-Signature", "")
    body = await request.body()
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(
            None, functools.partial(line_bot.handle_webhook, body, signature)
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return Response(content="OK", status_code=200)
