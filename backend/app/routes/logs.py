"""系統日誌與後台操作紀錄的檢視、下載。"""

import asyncio
import csv
import functools
import io
import logging
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Cookie, HTTPException
from fastapi.responses import Response

from app import app_state, config, web
from app.audit_log import RESULTS as AUDIT_RESULTS
from app.log_store import LEVEL_ORDER as LOG_LEVEL_ORDER

logger = logging.getLogger(__name__)
router = APIRouter()


def _log_view_params(level: str, q: str, hide_ips: bool) -> Tuple[str, str, bool]:
    level = (level or "DEBUG").strip().upper()
    if level not in LOG_LEVEL_ORDER:
        raise HTTPException(status_code=400, detail="未知的日誌等級")
    q = q or ""
    if len(q) > config.LOG_VIEW_QUERY_MAX_LENGTH:
        raise HTTPException(status_code=400, detail=f"搜尋文字最多 {config.LOG_VIEW_QUERY_MAX_LENGTH} 字")
    return level, q, hide_ips


def _log_file_info() -> Dict[str, Any]:
    return {
        "enabled": app_state.log_store.enabled,
        "error": app_state.log_store.error,
        "path": str(app_state.log_store.path),
        "size_bytes": app_state.log_store.total_bytes(),
        "max_bytes": config.LOG_FILE_MAX_BYTES * (config.LOG_FILE_BACKUP_COUNT + 1),
        "log_level": app_state.setting("log_level"),
    }


@router.get(config.API_ADMIN_LOGS_ROUTE, tags=["System"], summary="檢視系統日誌（僅最高管理者）")
async def get_system_logs(
    level: str = "DEBUG", q: str = "", hide_ips: bool = True,
    limit: int = config.LOG_VIEW_DEFAULT_LIMIT, before: Optional[str] = None, before_keep: int = 0,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可檢視系統日誌")
    level, q, hide_ips = _log_view_params(level, q, hide_ips)
    limit = max(1, min(limit, config.LOG_VIEW_MAX_LIMIT))
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, functools.partial(
        app_state.log_store.read, min_level=level, query=q, hide_ips=hide_ips,
        limit=limit, before=before, before_keep=before_keep,
    ))
    info = await loop.run_in_executor(None, _log_file_info)
    return {**result, **info}


@router.get(config.API_ADMIN_LOGS_DOWNLOAD_ROUTE, tags=["System"], summary="下載系統日誌（僅最高管理者）")
async def download_system_logs(
    level: str = "DEBUG", q: str = "", hide_ips: bool = True,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    username = web.require_super_admin(pb_session, "僅 admin 可下載系統日誌")
    level, q, hide_ips = _log_view_params(level, q, hide_ips)
    loop = asyncio.get_running_loop()
    content = await loop.run_in_executor(None, functools.partial(
        app_state.log_store.export, min_level=level, query=q, hide_ips=hide_ips,
    ))
    logger.warning("系統日誌已由 %s 下載（等級 ≥ %s，%s IP）", username, level, "遮蔽" if hide_ips else "含")
    filename = f"photobooth-log-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


def _audit_view_params(actor: str, result: str, q: str) -> Tuple[str, str, str]:
    actor = (actor or "").strip()
    result = (result or "").strip()
    q = q or ""
    if result and result not in AUDIT_RESULTS:
        raise HTTPException(status_code=400, detail="未知的結果篩選")
    if len(q) > config.AUDIT_VIEW_QUERY_MAX_LENGTH or len(actor) > config.AUDIT_VIEW_QUERY_MAX_LENGTH:
        raise HTTPException(status_code=400, detail=f"搜尋文字最多 {config.AUDIT_VIEW_QUERY_MAX_LENGTH} 字")
    return actor, result, q


@router.get(config.API_ADMIN_AUDIT_ROUTE, tags=["System"], summary="檢視後台操作紀錄（僅最高管理者）")
async def get_audit_log(
    actor: str = "", result: str = "", q: str = "",
    limit: int = config.AUDIT_VIEW_DEFAULT_LIMIT, before_id: Optional[int] = None,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可檢視操作紀錄")
    actor, result, q = _audit_view_params(actor, result, q)
    limit = max(1, min(limit, config.AUDIT_VIEW_MAX_LIMIT))
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, functools.partial(
        app_state.audit_log.read, actor=actor, result=result, query=q, limit=limit, before_id=before_id,
    ))
    size = await loop.run_in_executor(None, app_state.audit_log.total_bytes)
    return {
        **data,
        "size_bytes": size,
        "max_bytes": config.AUDIT_LOG_MAX_BYTES * (config.AUDIT_LOG_BACKUP_COUNT + 1),
        "error": app_state.audit_log.error,
    }


@router.get(config.API_ADMIN_AUDIT_DOWNLOAD_ROUTE, tags=["System"], summary="下載後台操作紀錄 CSV（僅最高管理者）")
async def download_audit_log(
    actor: str = "", result: str = "", q: str = "",
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    web.require_super_admin(pb_session, "僅 admin 可下載操作紀錄")
    actor, result, q = _audit_view_params(actor, result, q)

    def build() -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for row in app_state.audit_log.export_csv_rows(actor=actor, result=result, query=q):
            # 避免以試算表開啟時，帳號名稱等欄位被當成公式執行（CSV injection）
            writer.writerow(["'" + cell if cell[:1] in ("=", "+", "-", "@", "\t", "\r") else cell for cell in row])
        return buffer.getvalue()

    loop = asyncio.get_running_loop()
    content = await loop.run_in_executor(None, build)
    filename = f"photobooth-audit-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(
        # 加 BOM 讓 Excel 以 UTF-8 開啟中文
        content=("\ufeff" + content).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )
