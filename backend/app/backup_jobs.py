"""後台「建立並下載加密備份」的工作管理（單一程序、記憶體狀態）。

- 同一時間只允許一個備份在建立中；開始新的備份會刪除先前尚未下載的檔案。
- 建立中的備份可以取消（管理員按取消，或確認要執行會影響備份的其他操作時）；取消後檔案與金鑰立即清除。
- 每份備份產生專屬的隨機金鑰（只存在記憶體），與備份一起下載成 .pbkey 金鑰檔；伺服器不保存。
- 備份檔建立在 storage 之外的工作目錄；期限（expires_at）內備份檔與金鑰檔都可以重複下載，下載中斷不必重做。
  管理員按「完成並刪除」或到期時一併清除。正在下載時不清除，下載結束後重新計算期限，慢的連線才來得及重試。
- 明文不落盤：ZIP 直接串流進 AES-256-GCM 加密器。
"""
from __future__ import annotations

import logging
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from app import backup
from app.backup_crypto import new_backup_key
from app.errors import public_error

logger = logging.getLogger(__name__)

STATE_RUNNING = "running"
STATE_READY = "ready"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"


class BackupBusyError(RuntimeError):
    pass


class BackupCancelledError(RuntimeError):
    pass


@dataclass
class BackupJob:
    id: str
    owner: str
    include_sensitive: bool
    filename: str
    key_filename: str
    path: Path
    key: bytes = field(default_factory=new_backup_key, repr=False)
    state: str = STATE_RUNNING
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    expires_at: Optional[float] = None
    downloads: int = 0  # 正在進行的下載數
    bytes_done: int = 0
    bytes_total: int = 0
    size: int = 0
    error: Optional[str] = None
    backup_downloaded: bool = False

    def public(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "include_sensitive": self.include_sensitive,
            "filename": self.filename,
            "key_filename": self.key_filename,
            "backup_downloaded": self.backup_downloaded,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "expires_at": self.expires_at,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "size": self.size,
            "error": self.error,
        }


class BackupJobManager:
    def __init__(
        self,
        work_dir: Path,
        storage_dir: Path,
        *,
        ttl_seconds: float,
        free_space_margin: int,
        filename_prefix: str,
        extension: str,
        key_extension: str = ".pbkey",
    ):
        self.work_dir = Path(work_dir).resolve()
        self.storage_dir = Path(storage_dir).resolve()
        self.ttl_seconds = ttl_seconds
        self.free_space_margin = free_space_margin
        self.filename_prefix = filename_prefix
        self.extension = extension
        self.key_extension = key_extension
        self._lock = threading.Lock()
        self._jobs: Dict[str, BackupJob] = {}

    # ── 生命週期 ─────────────────────────────────────────────
    def validate_work_dir(self) -> None:
        if self.work_dir == self.storage_dir or self.work_dir.is_relative_to(self.storage_dir):
            raise ValueError("BACKUP_WORK_DIR 必須在 storage 目錄之外")
        if self.storage_dir.is_relative_to(self.work_dir):
            raise ValueError("BACKUP_WORK_DIR 不可包含 storage 目錄")

    def reset_work_dir(self) -> None:
        """啟動時清除上次異常結束殘留的備份檔。"""
        self.validate_work_dir()
        with self._lock:
            self._jobs.clear()
        if self.work_dir.exists():
            for entry in self.work_dir.iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)

    # ── 建立 ─────────────────────────────────────────────────
    def prepare(self, owner: str, include_sensitive: bool) -> BackupJob:
        """登記新工作（快速、可在事件迴圈呼叫）；實際建立由 run() 在背景執行緒進行。"""
        self.validate_work_dir()
        with self._lock:
            if any(job.state == STATE_RUNNING for job in self._jobs.values()):
                raise BackupBusyError("已有備份正在建立中，請稍候")
            for job in list(self._jobs.values()):
                self._discard_locked(job)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            suffix = "full" if include_sensitive else "no-credentials"
            stem = f"{self.filename_prefix}-{stamp}-{suffix}"
            filename = f"{stem}{self.extension}"
            job_id = secrets.token_urlsafe(16)
            job = BackupJob(
                id=job_id,
                owner=owner,
                include_sensitive=include_sensitive,
                filename=filename,
                key_filename=f"{stem}{self.key_extension}",
                path=self.work_dir / job_id / filename,
            )
            self._jobs[job_id] = job
            return job

    def run(self, job: BackupJob) -> None:
        def on_progress(done: int, total: int) -> None:
            if job.state == STATE_CANCELLED:
                raise BackupCancelledError()
            job.bytes_done = done
            job.bytes_total = total

        try:
            files, _ = backup.collect_backup_files(self.storage_dir, job.include_sensitive)
            needed = sum(_size(path) for path in files)
            job.bytes_total = needed
            job.path.parent.mkdir(parents=True, exist_ok=True)
            if problem := backup.space_problem(job.path.parent, needed + self.free_space_margin, "無法建立備份"):
                raise ValueError(problem)
            backup.create_backup(
                job.path,
                self.storage_dir,
                encryption_key=job.key,
                include_sensitive=job.include_sensitive,
                progress=on_progress,
            )
            with self._lock:
                if self._jobs.get(job.id) is not job or job.state != STATE_RUNNING:
                    # 建立期間被取消或清除
                    shutil.rmtree(job.path.parent, ignore_errors=True)
                    job.key = b""
                    return
                job.size = job.path.stat().st_size
                job.state = STATE_READY
                self._set_expiry(job)
            logger.info("✓ 已建立加密備份 %s（%d bytes）", job.filename, job.size)
        except Exception as exc:  # noqa: BLE001 — 錯誤需回報給後台
            shutil.rmtree(job.path.parent, ignore_errors=True)
            job.key = b""
            if job.state == STATE_CANCELLED:
                logger.info("✓ 已取消建立中的備份 %s", job.filename)
                return
            job.error = public_error(exc) if isinstance(exc, (ValueError, OSError)) else "建立備份失敗"
            job.state = STATE_FAILED
            self._set_expiry(job)
            logger.exception("✗ 建立備份失敗")

    def cancel_running(self, job_id: Optional[str] = None) -> Optional[BackupJob]:
        """取消建立中的備份（指定 job_id 時只取消該份）；回傳被取消的工作。

        狀態立即改為 cancelled（is_running() 隨即為 False），背景執行緒在下一個讀取區塊停止並刪除檔案。
        """
        with self._lock:
            for job in self._jobs.values():
                if job.state == STATE_RUNNING and (job_id is None or job.id == job_id):
                    self._cancel_locked(job)
                    return job
        return None

    def discard_changed(self, job: BackupJob) -> bool:
        """備份建立期間資料被改動：停止並刪除這份備份（剛好在改動時完成的也一樣）。"""
        with self._lock:
            if self._jobs.get(job.id) is not job or job.state not in (STATE_RUNNING, STATE_READY):
                return False
            finished = job.state == STATE_READY
            self._cancel_locked(job)
            if finished:
                self._remove_files_locked(job)
            return True

    def _cancel_locked(self, job: BackupJob) -> None:
        job.state = STATE_CANCELLED
        job.error = "備份已取消"
        job.key = b""
        self._set_expiry(job)

    def _set_expiry(self, job: BackupJob) -> None:
        job.finished_at = time.time()
        job.expires_at = job.finished_at + self.ttl_seconds

    def running(self) -> Optional[BackupJob]:
        with self._lock:
            return next((job for job in self._jobs.values() if job.state == STATE_RUNNING), None)

    def is_running(self) -> bool:
        return self.running() is not None

    # ── 查詢與下載 ───────────────────────────────────────────
    def latest_for(self, owner: str) -> Optional[BackupJob]:
        self.expire()
        with self._lock:
            jobs = [job for job in self._jobs.values() if job.owner == owner]
        return max(jobs, key=lambda job: job.created_at) if jobs else None

    def get(self, job_id: str, owner: str) -> Optional[BackupJob]:
        self.expire()
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None or job.owner != owner:
            return None
        return job

    def ready_for(self, job_id: str, owner: str) -> Optional[BackupJob]:
        """取得可下載的備份；期限內可以重複下載。"""
        self.expire()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner != owner or job.state != STATE_READY or not job.path.is_file():
                return None
            return job

    def begin_download(self, job: BackupJob) -> bool:
        """開始下載；這份備份剛好被刪除、取代或逾時清除時回傳 False。開始之後檔案會留到下載結束。"""
        with self._lock:
            if self._jobs.get(job.id) is not job or job.state != STATE_READY or not job.path.is_file():
                return False
            job.downloads += 1
            job.backup_downloaded = True
            return True

    def end_download(self, job: BackupJob) -> None:
        """下載完成或中斷都會呼叫：重新計算期限；下載途中已被刪除的，最後一個下載結束時清除檔案。"""
        with self._lock:
            job.downloads -= 1
            if self._jobs.get(job.id) is job and job.state == STATE_READY:
                job.expires_at = time.time() + self.ttl_seconds
            else:
                self._remove_files_locked(job)

    def delete(self, job_id: str, owner: str) -> bool:
        """刪除已建好的備份與金鑰。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner != owner or job.state != STATE_READY:
                return False
            self._discard_locked(job)
            return True

    def key_for(self, job_id: str, owner: str) -> Optional[BackupJob]:
        """取得已完成工作的金鑰（可重複下載，直到工作逾時或被新備份取代）。"""
        self.expire()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner != owner or job.state != STATE_READY:
                return None
            return job

    def expire(self) -> int:
        now = time.time()
        removed = 0
        with self._lock:
            for job in list(self._jobs.values()):
                if job.state != STATE_RUNNING and not job.downloads and job.expires_at and now > job.expires_at:
                    self._discard_locked(job)
                    removed += 1
        return removed

    def _discard_locked(self, job: BackupJob) -> None:
        self._jobs.pop(job.id, None)
        job.key = b""
        self._remove_files_locked(job)

    @staticmethod
    def _remove_files_locked(job: BackupJob) -> None:
        """已經開始的下載還要讀檔案，留給最後一個 end_download() 清除；Windows 也不能刪開啟中的檔案。"""
        if not job.downloads:
            shutil.rmtree(job.path.parent, ignore_errors=True)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0
