"""Cloudflare Tunnel。"""

import asyncio
import functools
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, HTTPException, Request

from app import cloudflared_manager, config, connection_settings, ngrok_manager, schemas, web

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
async def save_cloudflare_config(request: schemas.CloudflareConfigRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可修改 Cloudflare Tunnel 設定")
    try:
        token = cloudflared_manager.normalize_token(request.token)
        hostname = cloudflared_manager.normalize_hostname(request.hostname)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    cfg = connection_settings.read_cloudflare_config()
    cfg["mode"] = request.mode
    if token:
        cfg["token"] = token
    if hostname:
        cfg["hostname"] = hostname
    else:
        cfg.pop("hostname", None)
    try:
        connection_settings.write_cloudflare_config(cfg)
    except OSError as e:
        logger.error(f"Cloudflare Tunnel 設定儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="Cloudflare Tunnel 設定儲存失敗")
    mode, saved_token, saved_hostname = connection_settings.cloudflare_settings()
    return {"mode": mode, "has_token": saved_token is not None, "hostname": saved_hostname,
            "message": "Cloudflare Tunnel 設定已儲存"}


@router.post(f"{config.API_ADMIN_PREFIX}/cloudflare/install", tags=["Cloudflare"])
async def install_cloudflared(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可下載 cloudflared")
    loop = asyncio.get_running_loop()
    try:
        path = await loop.run_in_executor(None, cloudflared_manager.install_binary, config.CLOUDFLARED_BIN_DIR)
    except cloudflared_manager.CloudflaredError as e:
        raise HTTPException(status_code=500, detail=str(e))
    version = await loop.run_in_executor(None, cloudflared_manager.binary_version, path)
    logger.warning(f"⚠ {username} 下載 cloudflared {version or ''}")
    return {"binary_found": True, "binary_version": version, "message": f"cloudflared {version or ''} 已下載"}


@router.post(f"{config.API_ADMIN_PREFIX}/cloudflare/start", tags=["Cloudflare"])
async def start_cloudflare(http_request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    if ngrok_manager.is_active():
        raise HTTPException(status_code=409, detail="ngrok 執行中，請先停止 ngrok 再啟動 Cloudflare Tunnel")
    port = connection_settings.server_port(http_request)
    mode, token, hostname = connection_settings.cloudflare_settings()
    if mode == "token" and token is None:
        raise HTTPException(status_code=400, detail="請先設定 Tunnel Token，或透過環境變數 CLOUDFLARE_TUNNEL_TOKEN 注入")
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, functools.partial(
            cloudflared_manager.start, port, mode, token, hostname, config.CLOUDFLARED_BIN_DIR,
        ))
    except cloudflared_manager.CloudflaredError as e:
        raise HTTPException(status_code=500, detail=str(e))
    payload = await loop.run_in_executor(None, _cloudflare_status_payload, port)
    payload["message"] = "Cloudflare Tunnel 啟動成功" if payload["public_url"] else \
        "Cloudflare Tunnel 已連線，但沒有取得公開網域：請在設定填入 Cloudflare 後台設定的網域"
    return payload


@router.post(f"{config.API_ADMIN_PREFIX}/cloudflare/stop", tags=["Cloudflare"])
async def stop_cloudflare(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, cloudflared_manager.stop)
    return {"active": False, "public_url": None, "message": "Cloudflare Tunnel 已關閉"}
