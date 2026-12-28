"""Cloudflare Tunnel。"""

import asyncio
import functools
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request

from app import (
    app_state, auth, cloudflared_manager, config, connection_settings, ngrok_manager, schemas, step_up, tunnels, web,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _cloudflare_status_payload(port: int) -> Dict[str, Any]:
    mode, token, hostname = connection_settings.cloudflare_settings()
    binary = cloudflared_manager.find_binary(config.CLOUDFLARED_BIN_DIR)
    state = cloudflared_manager.status()
    return {
        **state,
        "configured_mode": mode,
        "has_token": token is not None,
        "token_from_env": connection_settings.cloudflare_env_token() is not None,
        "has_stored": connection_settings.cloudflare_has_stored(),
        "hostname": hostname,
        "hostname_from_env": connection_settings.cloudflare_env_hostname() is not None,
        "binary_found": binary is not None,
        "binary_version": cloudflared_manager.binary_version(binary) if binary else None,
        "can_download": cloudflared_manager.download_asset_name() is not None,
        "port": port,
        "ingress_mismatch": cloudflared_manager.ingress_port_mismatch(port) if state["active"] else None,
        "ngrok_active": ngrok_manager.is_active(),
    }


@router.get(f"{config.API_ADMIN_PREFIX}/cloudflare/status", tags=["Cloudflare"])
async def get_cloudflare_status(http_request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_auth(pb_session)
    loop = asyncio.get_running_loop()
    payload = await loop.run_in_executor(None, _cloudflare_status_payload, connection_settings.server_port(http_request))
    # 啟動失敗時看原因用；輸出含網域與連線位置，只給 admin
    payload["recent_output"] = cloudflared_manager.recent_output() if username == config.SUPER_ADMIN_USERNAME else []
    return payload


@router.post(f"{config.API_ADMIN_PREFIX}/cloudflare/config", tags=["Cloudflare"])
async def save_cloudflare_config(
    request: schemas.CloudflareConfigRequest, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可修改 Cloudflare Tunnel 設定")
    try:
        token = cloudflared_manager.normalize_token(request.token)
        hostname = cloudflared_manager.normalize_hostname(request.hostname)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        async with web.sensitive_change(permit):
            cfg = connection_settings.read_cloudflare_config()
            cfg["mode"] = request.mode
            if token:
                cfg["token"] = token
            if hostname:
                cfg["hostname"] = hostname
            else:
                cfg.pop("hostname", None)
            connection_settings.write_cloudflare_config(cfg)
            tunnels.settings_saved()
    except OSError as e:
        logger.error(f"Cloudflare Tunnel 設定儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="Cloudflare Tunnel 設定儲存失敗")
    mode, saved_token, saved_hostname = connection_settings.cloudflare_settings()
    return {"mode": mode, "has_token": saved_token is not None, "hostname": saved_hostname,
            "message": "Cloudflare Tunnel 設定已儲存"}


@router.delete(f"{config.API_ADMIN_PREFIX}/cloudflare/config", tags=["Cloudflare"])
async def clear_cloudflare_config(
    pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    """清除後台儲存的 Token 與網域，通道類型恢復預設；環境變數不受影響。"""
    web.require_super_admin(pb_session, "僅 admin 可修改 Cloudflare Tunnel 設定")
    if tunnels.in_use(tunnels.CLOUDFLARE):
        raise HTTPException(status_code=409, detail="請先停止 Cloudflare Tunnel 再清除憑證")
    try:
        async with web.sensitive_change(permit):
            connection_settings.clear_cloudflare_config()
            tunnels.settings_saved()
    except OSError as e:
        logger.error(f"Cloudflare Tunnel 憑證清除失敗: {e}")
        raise HTTPException(status_code=500, detail="Cloudflare Tunnel 憑證清除失敗")
    return {"message": "Cloudflare Tunnel 憑證已清除"}


@router.post(f"{config.API_ADMIN_PREFIX}/cloudflare/install", tags=["Cloudflare"])
async def install_cloudflared(
    pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可下載 cloudflared")
    loop = asyncio.get_running_loop()
    try:
        # 下載可能要幾分鐘：換上新檔案的當下，登入與再次驗證都必須仍然有效
        path = await loop.run_in_executor(
            None, cloudflared_manager.install_binary, config.CLOUDFLARED_BIN_DIR, functools.partial(auth.commit, permit),
        )
    except cloudflared_manager.CloudflaredError as e:
        raise HTTPException(status_code=500, detail=str(e))
    version = await loop.run_in_executor(None, cloudflared_manager.binary_version, path)
    logger.warning(f"⚠ {username} 下載 cloudflared {version or ''}")
    return {"binary_found": True, "binary_version": version, "message": f"cloudflared {version or ''} 已下載"}


@router.post(f"{config.API_ADMIN_PREFIX}/cloudflare/start", tags=["Cloudflare"])
async def start_cloudflare(
    http_request: Request, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可啟動 Cloudflare Tunnel")
    port = connection_settings.server_port(http_request)
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, tunnels.start, tunnels.CLOUDFLARE, port, permit)
    except tunnels.TunnelError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    payload = await loop.run_in_executor(None, _cloudflare_status_payload, port)
    payload["message"] = "Cloudflare Tunnel 啟動成功" if payload["public_url"] else \
        "Cloudflare Tunnel 已連線，但沒有取得公開網域：請在設定填入 Cloudflare 後台設定的網域"
    return payload


@router.post(f"{config.API_ADMIN_PREFIX}/cloudflare/stop", tags=["Cloudflare"])
async def stop_cloudflare(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, tunnels.stop, tunnels.CLOUDFLARE)
    except tunnels.TunnelError as e:
        if e.status == 500:  # 409 是有別的操作進行中，還沒有開始停止
            app_state.audit_note(**tunnels.stop_facts(tunnels.CLOUDFLARE))
        raise HTTPException(status_code=e.status, detail=str(e))
    return {"active": False, "public_url": None, "message": "Cloudflare Tunnel 已關閉"}
