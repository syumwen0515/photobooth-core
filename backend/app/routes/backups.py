"""加密備份與上傳還原（僅 admin）。"""

import asyncio
import functools
import logging
import shutil
from typing import Any, Dict, Optional
from urllib.parse import unquote

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response

from app import app_state, auth, backup, config, errors, mfa_tickets, restore_flow, schemas, step_up, storage_jobs, web
from app.backup_crypto import BackupKeyError
from app.backup_jobs import STATE_READY, STATE_RUNNING, BackupBusyError, BackupJob
from app.backup_keys import build_key_file, parse_key_file
from app.restore_jobs import EXPIRED_KEY, PendingRestore, RestoreBusyError, RestoreWindowExpiredError

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(f"{config.API_ADMIN_BACKUP_ROUTE}/status", tags=["Backup"], summary="備份狀態（僅最高管理者）")
async def get_backup_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可建立備份")
    job = app_state.backup_jobs.latest_for(username)
    return {
        "download_ttl_seconds": config.BACKUP_DOWNLOAD_TTL_SECONDS,
        "job": job.public() if job else None,
    }


@router.post(config.API_ADMIN_BACKUP_ROUTE, tags=["Backup"], summary="建立加密備份（僅最高管理者）")
async def create_admin_backup(
    body: schemas.BackupCreateRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可建立備份")
    # 下載備份等同取得所有照片與設定：每次再次驗證
    storage_jobs.require_idle()
    permit = await verification.confirm(body.password, body.code)
    loop = asyncio.get_running_loop()
    try:
        async with web.sensitive_change(permit):
            storage_jobs.require_idle()
            job = app_state.backup_jobs.prepare(username, body.include_sensitive)
    except BackupBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    loop.run_in_executor(None, app_state.backup_jobs.run, job)
    logger.info(f"✓ {username} 開始建立備份（含敏感資料: {body.include_sensitive}）")
    return {"job": job.public()}


@router.get(f"{config.API_ADMIN_BACKUP_ROUTE}/{{job_id}}", tags=["Backup"], summary="查詢備份進度")
async def get_admin_backup_job(job_id: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可建立備份")
    job = app_state.backup_jobs.get(job_id, username)
    if job is None:
        raise HTTPException(status_code=404, detail="找不到備份，可能已經刪除或逾時")
    return {"job": job.public()}


@router.delete(f"{config.API_ADMIN_BACKUP_ROUTE}/{{job_id}}", tags=["Backup"], summary="取消建立中的備份，或刪除已建好的備份")
async def cancel_admin_backup(
    job_id: str, body: Optional[schemas.PasswordConfirmRequest] = None, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """依這份備份現在的狀態決定：取消建立中的只需要登入，刪除已建好的每次再次驗證。"""
    username = web.require_super_admin(pb_session, "僅 admin 可建立備份")
    jobs = app_state.backup_jobs
    job = jobs.get(job_id, username)
    if job and job.state == STATE_RUNNING:
        async with web.sensitive_change(auth.SessionPermit(pb_session)):
            cancelled = jobs.cancel_running(job_id)
        if cancelled:
            app_state.audit_note(result="取消建立中的備份")
            logger.info(f"✓ {username} 取消建立中的備份 {job.filename}")
            return {"job": job.public()}
        if job.state == STATE_READY:  # 等待期間剛好完成：沒有再次驗證，不能當成刪除
            raise HTTPException(status_code=409, detail="備份剛剛建立完成，沒有取消。要刪除請再次驗證")
    elif job and job.state == STATE_READY:
        permit = await verification.confirm(body.password if body else None, body.code if body else "")
        async with web.sensitive_change(permit):
            deleted = jobs.delete(job_id, username)
        if deleted:
            app_state.audit_note(result="刪除已建好的備份")
            logger.info(f"✓ {username} 刪除已建好的備份 {job.filename}")
            return {"job": None}
    raise HTTPException(status_code=404, detail="找不到這份備份，可能已經刪除或逾時")


class _BackupDownload(FileResponse):
    """記錄下載從開始到結束（含中斷），下載途中才不會因為逾時被清除。

    一次授權只能送出一次，所以一定從頭送出整個檔案：不接受 Range，也告訴瀏覽器不支援分段，
    免得手機瀏覽器同時要求好幾段，第一段用掉授權後其他段都被拒絕。
    """

    def __init__(self, job: BackupJob, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.headers["Accept-Ranges"] = "none"
        self._job = job

    async def __call__(self, scope, receive, send) -> None:
        scope = {**scope, "headers": [item for item in scope["headers"] if item[0] not in (b"range", b"if-range")]}
        jobs = app_state.backup_jobs
        if not jobs.begin_download(self._job):  # 核對授權的期間剛好被刪除或清除
            raise _backup_gone()
        try:
            await super().__call__(scope, receive, send)
        finally:
            jobs.end_download(self._job)


def _backup_gone() -> HTTPException:
    return HTTPException(status_code=404, detail="找不到備份，可能已經刪除或逾時，請重新建立")


def _ready_backup(job_id: str, username: str) -> BackupJob:
    job = app_state.backup_jobs.ready_for(job_id, username)
    if job is None:
        raise _backup_gone()
    return job


@router.post(f"{config.API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download", tags=["Backup"], summary="再次驗證，取得下載這份備份一次的授權")
async def authorize_admin_backup_download(
    job_id: str, body: schemas.PasswordConfirmRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, int]:
    """備份可能有好幾 GB，要由瀏覽器直接下載存檔，而下載網址不能帶密碼；所以先在這裡驗證，授權只記在伺服器。"""
    username = web.require_super_admin(pb_session, "僅 admin 可下載備份")
    _ready_backup(job_id, username)
    await verification.confirm(
        body.password, body.code,
        lambda: mfa_tickets.allow_download(verification.token, job_id, verification.identity),
    )
    return {"expires_in": config.BACKUP_DOWNLOAD_GRANT_SECONDS}


@router.get(f"{config.API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download", tags=["Backup"], summary="下載加密備份（要先取得授權，一次授權下載一次）")
async def download_admin_backup(job_id: str, pb_session: Optional[str] = Cookie(default=None)) -> FileResponse:
    username = web.require_super_admin(pb_session, "僅 admin 可下載備份")
    job = _ready_backup(job_id, username)
    if not await step_up.in_thread(mfa_tickets.take_download, auth.SessionPermit(pb_session), job_id):
        raise step_up.StepUpRequired()
    logger.info(f"✓ {username} 下載備份 {job.filename}")
    return _BackupDownload(
        job, str(job.path),
        media_type=config.BACKUP_MEDIA_TYPE,
        filename=job.filename,
        headers={"Cache-Control": "no-store"},
    )


@router.post(f"{config.API_ADMIN_BACKUP_ROUTE}/{{job_id}}/key", tags=["Backup"], summary="再次驗證，下載這份備份專屬的金鑰檔")
async def download_admin_backup_key(
    job_id: str, body: schemas.PasswordConfirmRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Response:
    username = web.require_super_admin(pb_session, "僅 admin 可下載備份")
    job = app_state.backup_jobs.key_for(job_id, username)
    if job is None or not job.key:
        raise HTTPException(status_code=404, detail="找不到這份備份的金鑰，可能已逾時，請重新建立備份")
    permit = await verification.confirm(body.password, body.code)
    async with web.sensitive_change(permit):
        job = app_state.backup_jobs.key_for(job_id, username)  # 驗證期間可能已經刪除
    if job is None or not job.key:
        raise HTTPException(status_code=404, detail="找不到這份備份的金鑰，可能已逾時，請重新建立備份")
    content = build_key_file(job.key, backup_file=job.filename)
    logger.info(f"✓ {username} 下載備份金鑰檔 {job.key_filename}")
    return Response(
        content=content,
        media_type=config.BACKUP_KEY_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{job.key_filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(config.API_ADMIN_RESTORE_STATUS_ROUTE, tags=["Backup"], summary="還原狀態（僅最高管理者）")
async def get_restore_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可還原備份")
    pending = app_state.restore_jobs.pending_for(username)
    space = None
    if pending and pending.info and not app_state.maintenance_active:
        space = await asyncio.get_running_loop().run_in_executor(None, _restore_space, pending)
    return {
        "max_upload_bytes": config.BACKUP_RESTORE_MAX_UPLOAD_BYTES,
        "window_seconds": app_state.setting("backup_restore_window_seconds"),
        "last_expired": app_state.restore_jobs.last_expired,
        "maintenance": app_state.maintenance_active,
        "pending": pending.public() if pending else None,
        "space": space,
        "last_result": app_state.restore_jobs.last_result,
    }


def _restore_space(pending: PendingRestore) -> Dict[str, Any]:
    """已驗證的備份還原時需要與目前剩餘的空間；problem 為 None 表示足夠。"""
    parent = config.STORAGE_DIR.resolve().parent
    required = backup.restore_space_needed(pending.path.stat().st_size, pending.info["total_bytes"])
    return {
        "required_bytes": required,
        "free_bytes": shutil.disk_usage(parent).free,
        "problem": backup.space_problem(parent, required, "無法還原"),
    }


async def _stream_request_to_file(request: Request, pending) -> int:
    destination = pending.path
    loop = asyncio.get_running_loop()
    handle = await loop.run_in_executor(None, functools.partial(destination.open, "xb"))
    size = 0
    buffer = bytearray()
    try:
        async for chunk in request.stream():
            app_state.restore_jobs.check_window(pending)
            size += len(chunk)
            if size > config.BACKUP_RESTORE_MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="備份檔超過上傳大小限制")
            buffer += chunk
            if len(buffer) >= config.BACKUP_UPLOAD_WRITE_CHUNK_BYTES:
                await loop.run_in_executor(None, handle.write, bytes(buffer))
                buffer.clear()
        if buffer:
            await loop.run_in_executor(None, handle.write, bytes(buffer))
    finally:
        await loop.run_in_executor(None, handle.close)
    return size


@router.post(config.API_ADMIN_RESTORE_UPLOAD_ROUTE, tags=["Backup"], summary="上傳加密備份並驗證（僅最高管理者）")
async def upload_restore_backup(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可還原備份")
    if problem := await asyncio.get_running_loop().run_in_executor(None, backup.restore_location_problem, config.STORAGE_DIR):
        # 先擋下，免得上傳好幾 GB 後才在維護模式中失敗
        raise HTTPException(status_code=409, detail=problem)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit():
        problem = await asyncio.get_running_loop().run_in_executor(
            None, backup.upload_space_problem, int(declared), config.BACKUP_WORK_DIR.parent, config.STORAGE_DIR,
            config.BACKUP_FREE_SPACE_MARGIN_BYTES,
        )
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    filename = unquote(request.headers.get(config.BACKUP_RESTORE_FILENAME_HEADER, "")) or "backup.pbbak"
    storage_jobs.require_idle(request)
    try:
        pending = app_state.restore_jobs.begin_upload(username, filename)
    except RestoreBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    try:
        size = await _stream_request_to_file(request, pending)
        if size:
            app_state.restore_jobs.mark_uploaded(pending, size)
    except BaseException as exc:
        app_state.restore_jobs.fail(pending, "上傳未完成")
        if isinstance(exc, RestoreWindowExpiredError):
            raise HTTPException(status_code=408, detail=str(exc))
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, OSError):
            logger.exception("無法儲存上傳的備份")
            raise HTTPException(status_code=500, detail=f"無法儲存上傳的備份: {errors.public_error(exc)}")
        raise
    if size == 0:
        app_state.restore_jobs.fail(pending, "上傳的檔案是空的")
        raise HTTPException(status_code=400, detail="上傳的檔案是空的")
    logger.info(f"✓ {username} 上傳備份 {pending.filename}（{size} bytes），等待金鑰檔")
    return {"pending": pending.public()}


@router.post(f"{config.API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/key", tags=["Backup"], summary="提供金鑰檔並驗證已上傳的備份")
async def verify_restore_with_key(
    pending_id: str, body: schemas.BackupKeyFileRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可還原備份")
    try:
        key, _ = parse_key_file(body.content.encode("utf-8"))
    except BackupKeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    waiting = app_state.restore_jobs.pending_for(username)
    if waiting and waiting.id == pending_id:
        storage_jobs.require_idle(request)
    pending = app_state.restore_jobs.start_verify(pending_id, username)
    if pending is None:
        expired = app_state.restore_jobs.last_expired
        if expired and expired["reason"] == EXPIRED_KEY:
            raise HTTPException(status_code=404, detail=f"「{expired['filename']}」已超過上傳時限並刪除，請重新上傳")
        raise HTTPException(status_code=404, detail="找不到等待金鑰的備份，請重新上傳")
    asyncio.get_running_loop().run_in_executor(None, app_state.restore_jobs.verify, pending, key)
    logger.info(f"✓ {username} 提供金鑰檔，開始驗證 {pending.filename}")
    return {"pending": pending.public()}


@router.delete(config.API_ADMIN_RESTORE_UPLOAD_ROUTE, tags=["Backup"], summary="取消待還原的備份")
async def cancel_restore_upload(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可還原備份")
    try:
        removed = app_state.restore_jobs.discard(username)
    except RestoreBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"removed": removed}


@router.post(f"{config.API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/confirm", tags=["Backup"], summary="確認還原（進入維護模式）")
async def confirm_restore(
    pending_id: str, body: schemas.PasswordConfirmRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可還原備份")
    ready = app_state.restore_jobs.pending_for(username)
    if ready is None or ready.id != pending_id:
        raise HTTPException(status_code=404, detail="找不到已驗證的備份，請重新上傳")
    if ready.info and not app_state.restore_jobs.is_busy():
        # 進入維護模式之前就先檢查，不足時備份仍保留，清出空間後可以再試
        space = await asyncio.get_running_loop().run_in_executor(None, _restore_space, ready)
        if space["problem"]:
            raise HTTPException(status_code=409, detail=space["problem"])
    storage_jobs.require_free()
    permit = await verification.confirm(body.password, body.code)
    async with web.sensitive_change(permit):
        storage_jobs.require_idle(request)
        pending = app_state.restore_jobs.claim(pending_id, username)
    if pending is None:
        raise HTTPException(status_code=404, detail="找不到已驗證的備份，請重新上傳")
    app_state.restore_task = asyncio.create_task(restore_flow.run_restore(pending, pending.key, username, request))
    return {"state": "restoring"}


@router.get(f"{config.API_ADMIN_RESTORE_ROUTE}/previous", tags=["Backup"], summary="列出還原前保留的資料")
async def list_previous_storage(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可管理還原前資料")
    entries = await asyncio.get_running_loop().run_in_executor(None, backup.list_pre_restore_dirs, config.STORAGE_DIR)
    return {"entries": entries}


@router.post(f"{config.API_ADMIN_RESTORE_ROUTE}/previous/{{name}}/delete", tags=["Backup"], summary="永久刪除還原前保留的資料")
async def delete_previous_storage(
    name: str, body: schemas.PasswordConfirmRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, str]:
    username = web.require_super_admin(pb_session, "僅 admin 可管理還原前資料")
    permit = await verification.confirm(body.password, body.code)
    async with web.sensitive_change(permit):  # 刪除較久，在這裡面只啟動
        deleting = asyncio.get_running_loop().run_in_executor(None, backup.delete_pre_restore_dir, name, config.STORAGE_DIR)
    try:
        await deleting
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    logger.warning(f"⚠ {username} 永久刪除還原前資料 {name}")
    return {"message": "已刪除"}
