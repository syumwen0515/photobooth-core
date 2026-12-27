"""備份、還原與重置都會動到整個 storage：一次只能執行一個。

這裡的檢查與接著登記工作（prepare、begin_upload、claim、reset_active）之間不可以有 await，
否則兩個請求可能同時通過檢查。
"""

import logging
from typing import Optional

from fastapi import HTTPException, Request

from app import app_state, config, photo_deletion

logger = logging.getLogger(__name__)


def _conflict() -> Optional[str]:
    if app_state.reset_active:
        return "系統重置正在進行中，請稍後再試"
    if app_state.maintenance_active or app_state.restore_jobs.is_busy():
        return "正在上傳、驗證或還原備份，請稍後再試"
    if photo_deletion.in_progress():
        return "正在刪除照片，請稍後再試"
    return None


def require_free() -> None:
    """再次驗證之前先檢查：驗證碼只能用一次，不要用掉之後才說不能執行。真正執行時仍要呼叫 require_idle()。"""
    if problem := _conflict():
        raise HTTPException(status_code=409, detail=problem)


def backup_stop_confirmed(request: Request) -> bool:
    return request.headers.get(config.BACKUP_CANCEL_CONFIRM_HEADER) == "1"


def stop_confirmed_backup(request: Request) -> None:
    """在大量改動資料之前停止備份，不讓它邊讀邊被刪除檔案；只停止 admin 送出請求時確認過的那一份。"""
    confirmed = getattr(request.state, "confirmed_backup", None)
    if confirmed is not None and (job := app_state.backup_jobs.cancel_running(confirmed.id)):
        logger.warning("⚠ 確認執行 %s %s，已停止建立中的備份 %s", request.method, request.url.path, job.filename)


def refuse_started_job(request: Request) -> None:
    """等待驗證或帳號鎖的期間，別人可能已經開始整體操作；刪除照片在提交點再確認一次。

    上傳與驗證備份不影響照片，也允許同時進行好幾個刪除，所以不用 require_idle()。
    建立中的備份必須是 admin 送出請求時確認停止的那一份，光看請求標頭不夠：等待期間可能換成另一份。
    """
    if app_state.reset_active:
        raise HTTPException(status_code=409, detail="系統重置正在進行中，請稍後再試")
    if app_state.maintenance_active or app_state.restore_jobs.is_restoring():
        raise HTTPException(status_code=409, detail="正在還原備份，請稍後再試")
    running = app_state.backup_jobs.running()
    if running is not None and running is not getattr(request.state, "confirmed_backup", None):
        raise HTTPException(status_code=409, detail="備份正在建立中，請稍後再試")


def require_idle(request: Optional[Request] = None) -> None:
    """確認沒有其他整體操作在進行，否則回 409。

    傳入 request 時，管理員確認要停止的那一份備份會在這裡停止；執行中的是另一份時仍回 409。呼叫前要先檢查權限、密碼與內容，
    免得備份停了，操作卻沒有成功。
    """
    if problem := _conflict():
        raise HTTPException(status_code=409, detail=problem)
    if request is not None:
        stop_confirmed_backup(request)
    if app_state.backup_jobs.is_running():
        raise HTTPException(status_code=409, detail="備份正在建立中，請稍後再試")
