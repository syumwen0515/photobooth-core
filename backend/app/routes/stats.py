"""活動統計與儲存空間狀態（後台）。"""

import asyncio
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie

from app import app_state, config, persistence, photo_stats, storage_space, web

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(config.API_ADMIN_STATS_ROUTE, tags=["Stats"], summary="活動統計")
async def get_stats(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    return photo_stats.summary()


@router.post(f"{config.API_ADMIN_STATS_ROUTE}/reset", tags=["Stats"], summary="活動統計歸零（僅最高管理者）")
async def reset_stats(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可將統計歸零")
    photo_stats.reset()
    logger.warning("⚠ %s 已將活動統計歸零", username)
    return photo_stats.summary()


@router.get(f"{config.API_ADMIN_PREFIX}/storage-status", tags=["System"], summary="照片儲存空間與損壞的設定檔")
async def get_storage_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    status = await asyncio.get_running_loop().run_in_executor(None, storage_space.status)
    settings = app_state.runtime_settings
    return {
        **status, "damaged_files": persistence.damaged_files(),
        "settings_problem": settings.problem and {"reason": settings.problem.reason, "restricted": settings.restricted},
    }
