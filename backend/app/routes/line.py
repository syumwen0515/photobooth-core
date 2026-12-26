"""LINE BOT 設定與 Webhook。"""

import asyncio
import functools
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import Response

from app import auth_errors, config, connection_settings, line_bot, schemas, step_up, web

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(f"{config.API_ADMIN_PREFIX}/line/config", tags=["LINE"])
async def get_line_config(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    base = connection_settings.get_public_base_url()
    return {
        "configured": line_bot.is_configured(),
        "webhook_url": f"{base}/api/line/webhook" if base else "",
        "from_env": connection_settings.line_env_config() is not None,
        "has_stored": config.LINE_CONFIG_FILE.exists(),
        "verification": line_bot.verification(),
        "signature_rejected": line_bot.signature_rejected(),
    }


@router.post(f"{config.API_ADMIN_PREFIX}/line/config", tags=["LINE"])
async def save_line_config(
    request: schemas.LineConfigRequest, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    """先向 LINE 確認 Access Token：LINE 明確不接受就不儲存；連不到 LINE 時仍儲存並標示尚未驗證。"""
    web.require_super_admin(pb_session, "僅 admin 可修改 LINE BOT 設定")
    if connection_settings.line_env_config() is not None:
        raise HTTPException(status_code=409, detail="LINE 憑證由環境變數設定，不能在後台修改")
    secret, token = request.channel_secret.strip(), request.channel_access_token.strip()
    if not secret or not token:
        raise HTTPException(status_code=400, detail="Channel Secret 與 Access Token 不得為空")
    if any(not value.isascii() or any(ch.isspace() for ch in value) for value in (secret, token)):
        raise HTTPException(status_code=400, detail="Channel Secret 與 Access Token 不能有空白或中文，請重新複製")
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, line_bot.check_access_token, token)
    if result["state"] == "invalid":
        raise HTTPException(status_code=400, detail=result["detail"])
    try:
        async with web.sensitive_change(permit):
            connection_settings.save_line_config(secret, token)
            connection_settings.init_line_bot({"channel_secret": secret, "channel_access_token": token})
    except auth_errors.HANDLED:
        raise
    except Exception as e:
        logger.error(f"LINE BOT 設定儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="LINE BOT 設定儲存失敗")
    return {"message": "LINE BOT 設定已儲存並套用", "verification": line_bot.set_verification(result)}


@router.post(f"{config.API_ADMIN_PREFIX}/line/verify", tags=["LINE"])
async def verify_line_config(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    if not line_bot.is_configured():
        raise HTTPException(status_code=400, detail="請先設定 LINE BOT")
    result = await asyncio.get_running_loop().run_in_executor(None, connection_settings.verify_line_bot)
    return {"verification": result}


@router.delete(f"{config.API_ADMIN_PREFIX}/line/config", tags=["LINE"])
async def clear_line_config(
    pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    """清除後台儲存的憑證並停用 LINE BOT；憑證由環境變數提供時會繼續使用。"""
    web.require_super_admin(pb_session, "僅 admin 可修改 LINE BOT 設定")
    try:
        async with web.sensitive_change(permit):
            connection_settings.clear_line_config()
    except OSError as e:
        logger.error(f"LINE 憑證清除失敗: {e}")
        raise HTTPException(status_code=500, detail="LINE 憑證清除失敗")
    connection_settings.reload_line_bot()
    return {"message": "LINE 憑證已清除"}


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
