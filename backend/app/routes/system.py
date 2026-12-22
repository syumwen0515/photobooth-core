"""服務狀態、健康檢查與效能診斷。"""

import asyncio
import logging
import shutil
import tempfile
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, HTTPException
from fastapi.responses import JSONResponse

from app import app_state, auth, config, connection_settings, lifecycle, realtime, thumbnails, web
from app.routes import gallery

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/api", tags=["System"])
async def read_root() -> Dict[str, Any]:
    return {
        "status": "online",
        "message": "拍貼機後端核心正在運作中",
        "version": config.APP_VERSION,
        "timestamp": datetime.now().isoformat(),
    }


@router.get(config.HEALTH_LIVE_ROUTE, tags=["System"], include_in_schema=False)
async def health_live() -> Dict[str, str]:
    return {"status": "live"}


@router.get("/health/ready", tags=["System"], include_in_schema=False)
async def health_ready() -> JSONResponse:
    storage_writable = False
    storage_free_bytes = 0
    try:
        usage = shutil.disk_usage(config.STORAGE_DIR)
        storage_free_bytes = usage.free
        with tempfile.NamedTemporaryFile(dir=config.STORAGE_DIR, prefix=".ready-", delete=True):
            pass
        storage_writable = True
    except OSError:
        logger.exception("Readiness check could not access application storage")

    watcher_running = bool(lifecycle.incoming_observer and lifecycle.incoming_observer.is_alive())
    background_tasks_running = all(task and not task.done() for task in (lifecycle.cleanup_task, lifecycle.perf_task))
    checks = {
        "storage_writable": storage_writable,
        "storage_space": storage_free_bytes >= app_state.setting("min_free_storage_bytes"),
        "watcher_running": watcher_running,
        "background_tasks_running": background_tasks_running,
    }
    is_ready = all(checks.values())
    return JSONResponse(
        {
            "status": "ready" if is_ready else "not_ready",
            "checks": checks,
            "storage_free_bytes": storage_free_bytes,
        },
        status_code=200 if is_ready else 503,
    )


@router.get("/api/ngrok-url", tags=["Public"], summary="取得 ngrok 公開網址（公開）")
async def get_ngrok_url_public() -> Dict[str, Any]:
    # 名稱沿用舊版；Cloudflare Tunnel 執行中時回傳它的網址
    return {"public_url": connection_settings.active_tunnel_url()}


@router.get(f"{config.API_ADMIN_PREFIX}/diagnostics", tags=["System"], summary="效能診斷（僅最高管理者）")
async def get_diagnostics(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    if web.require_auth(pb_session) != config.SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail="僅 admin 可查看系統效能")

    def _collect() -> Dict[str, Any]:
        thumbs = [f for f in config.THUMB_DIR.iterdir() if f.is_file()]
        return {
            "thumb_files": len(thumbs),
            "thumb_mb": round(sum(f.stat().st_size for f in thumbs) / 1048576, 1),
            "incoming_files": len(gallery.scan_incoming_names()),
        }

    info = await asyncio.get_running_loop().run_in_executor(None, _collect)
    info.update({
        "ws_connections": len(realtime.manager.active_connections),
        "thumb_inflight": len(thumbnails.thumb_inflight),
        "sessions": len(auth._sessions),
        "sample_interval": config.PERF_SAMPLE_INTERVAL,
        "history": list(lifecycle.perf_history),
    })
    usage = await asyncio.get_running_loop().run_in_executor(None, shutil.disk_usage, config.STORAGE_DIR)
    info["storage_total_bytes"] = usage.total
    info["storage_free_bytes"] = usage.free
    return info
