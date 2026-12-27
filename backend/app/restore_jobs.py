"""後台「上傳加密備份並還原」的狀態管理（單一程序、記憶體狀態）。

流程：上傳備份（串流寫到 storage 之外）→ 提供同一組的 .pbkey 金鑰檔 → 背景完整解密驗證並產生摘要 →
管理員確認 → 由 restore_flow.py 進入維護模式執行還原。同一時間只保留一份待還原的備份。
金鑰只保存在記憶體，配錯金鑰時保留已上傳的備份，可改用正確的金鑰檔重試。
從開始上傳起有時限（window_seconds）：時限內必須上傳完備份檔並送出金鑰檔，否則上傳檔會被刪除。
驗證完成後改為 ttl_seconds 內要確認還原。畫面上顯示的期限就是 PendingRestore.deadline，只依它判斷是否過期。
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from app import backup
from app.backup_crypto import BackupKeyError
from app.errors import public_error

logger = logging.getLogger(__name__)

STATE_UPLOADING = "uploading"
STATE_AWAITING_KEY = "awaiting_key"
STATE_VERIFYING = "verifying"
STATE_VERIFIED = "verified"
STATE_INVALID = "invalid"
STATE_RESTORING = "restoring"

# 過期的原因（後台依此顯示說明）
EXPIRED_KEY = "key"          # 沒有在時限內送出同一組的金鑰檔
EXPIRED_CONFIRM = "confirm"  # 驗證完成後沒有確認還原

_BUSY_STATES = (STATE_UPLOADING, STATE_VERIFYING, STATE_RESTORING)


class RestoreBusyError(RuntimeError):
    pass


class RestoreWindowExpiredError(RuntimeError):
    pass


@dataclass
class PendingRestore:
    id: str
    owner: str
    path: Path
    filename: str
    state: str = STATE_UPLOADING
    created_at: float = field(default_factory=time.time)
    deadline: float = 0.0
    uploaded_bytes: int = 0
    finished_at: Optional[float] = None
    info: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    key: Optional[bytes] = field(default=None, repr=False)

    def public(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "filename": self.filename,
            "uploaded_bytes": self.uploaded_bytes,
            "created_at": self.created_at,
            "deadline": self.deadline,
            "info": self.info,
            "error": self.error,
        }


class RestoreManager:
    def __init__(self, work_dir: Path, ttl_seconds: float, window_seconds: float = 60 * 60):
        self.upload_dir = Path(work_dir).resolve() / "restore"
        self.work_dir = Path(work_dir).resolve()
        self.ttl_seconds = ttl_seconds
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._pending: Optional[PendingRestore] = None
        self.last_expired: Optional[Dict[str, Any]] = None
        self.last_result: Optional[Dict[str, Any]] = None

    # ── 上傳 ─────────────────────────────────────────────────
    def begin_upload(self, owner: str, filename: str) -> PendingRestore:
        with self._lock:
            if self._pending and self._pending.state in _BUSY_STATES:
                raise RestoreBusyError("已有備份正在上傳、驗證或還原中")
            self._discard_locked()
            self.last_expired = None
            self.upload_dir.mkdir(parents=True, exist_ok=True)
            pending_id = secrets.token_urlsafe(16)
            now = time.time()
            safe_name = "".join(ch for ch in filename if ch.isalnum() or ch in "-_.")[:120] or "backup.pbbak"
            self._pending = PendingRestore(
                id=pending_id, owner=owner, filename=safe_name,
                path=self.upload_dir / f"{pending_id}.pbbak",
                created_at=now, deadline=now + self.window_seconds,
            )
            return self._pending

    def fail(self, pending: PendingRestore, message: str) -> None:
        with self._lock:
            pending.state = STATE_INVALID
            pending.key = None
            pending.error = message
            pending.finished_at = time.time()
        pending.path.unlink(missing_ok=True)

    def check_window(self, pending: PendingRestore) -> None:
        """上傳中定期呼叫；超過時限時拋出 RestoreWindowExpiredError。"""
        if time.time() > pending.deadline:
            raise RestoreWindowExpiredError(f"「{pending.filename}」超過上傳時限，已停止上傳；請重新上傳，或到「系統 → 維運參數」調高還原上傳時限")

    def mark_uploaded(self, pending: PendingRestore, size: int) -> None:
        self.check_window(pending)
        with self._lock:
            pending.uploaded_bytes = size
            pending.state = STATE_AWAITING_KEY
            pending.finished_at = time.time()

    def start_verify(self, pending_id: str, owner: str) -> Optional[PendingRestore]:
        """備份已上傳、等待金鑰時才可開始驗證。"""
        self.expire()
        with self._lock:
            pending = self._pending
            if (
                pending is None or pending.id != pending_id or pending.owner != owner
                or pending.state != STATE_AWAITING_KEY or not pending.path.is_file()
                or time.time() > pending.deadline
            ):
                return None
            pending.state = STATE_VERIFYING
            pending.error = None
            return pending

    def verify(self, pending: PendingRestore, encryption_key: bytes) -> None:
        """在背景執行緒完整解密與驗證；成功後 state=verified 並附上摘要。"""
        pending.state = STATE_VERIFYING
        try:
            info = backup.inspect_backup(pending.path, encryption_key, self.upload_dir)
        except BackupKeyError as exc:
            # 金鑰與備份不是同一組：保留已上傳的備份，讓管理員改選金鑰檔
            logger.warning("✗ 金鑰檔與上傳的備份不符: %s", exc)
            with self._lock:
                pending.state = STATE_AWAITING_KEY
                pending.error = str(exc)
                pending.finished_at = time.time()
            return
        except Exception as exc:  # noqa: BLE001 — 錯誤需回報給後台
            message = public_error(exc) if isinstance(exc, (ValueError, OSError)) else "備份驗證失敗"
            logger.warning("✗ 上傳的備份驗證失敗: %s", exc)
            self.fail(pending, message)
            return
        with self._lock:
            if self._pending is not pending:
                pending.path.unlink(missing_ok=True)
                return
            pending.info = info
            pending.key = encryption_key
            pending.state = STATE_VERIFIED
            pending.finished_at = time.time()
            pending.deadline = pending.finished_at + self.ttl_seconds
        logger.info("✓ 上傳的備份已驗證（%d 個檔案）", info["file_count"])

    # ── 查詢、取消、確認 ─────────────────────────────────────
    def pending_for(self, owner: str) -> Optional[PendingRestore]:
        self.expire()
        with self._lock:
            pending = self._pending
        if pending is None or pending.owner != owner:
            return None
        return pending

    def is_busy(self) -> bool:
        with self._lock:
            return bool(self._pending and self._pending.state in _BUSY_STATES)

    def is_restoring(self) -> bool:
        with self._lock:
            return bool(self._pending and self._pending.state == STATE_RESTORING)

    def discard(self, owner: str) -> bool:
        with self._lock:
            pending = self._pending
            if pending is None or pending.owner != owner:
                return False
            if pending.state in _BUSY_STATES:
                raise RestoreBusyError("備份正在上傳、驗證或還原中，無法取消")
            self._discard_locked()
            return True

    def claim(self, pending_id: str, owner: str) -> Optional[PendingRestore]:
        self.expire()
        with self._lock:
            pending = self._pending
            if (
                pending is None
                or pending.id != pending_id
                or pending.owner != owner
                or pending.state != STATE_VERIFIED
                or not pending.path.is_file()
            ):
                return None
            pending.state = STATE_RESTORING
            return pending

    def release(self, pending: PendingRestore, result: Dict[str, Any]) -> None:
        """還原還沒開始就取消：保留已驗證的備份，不必重新上傳就能再試一次。"""
        with self._lock:
            self.last_result = result
            pending.state = STATE_VERIFIED
            pending.deadline = time.time() + self.ttl_seconds

    def finish(self, pending: PendingRestore, result: Dict[str, Any]) -> None:
        with self._lock:
            self.last_result = result
            if self._pending is pending:
                self._pending = None
        pending.key = None
        pending.path.unlink(missing_ok=True)

    def expire(self) -> bool:
        """刪除逾時的待還原備份；回傳是否刪除。

        - 等待金鑰或等待確認：超過 deadline 即刪除，並記下檔名與原因供後台顯示。
        - 驗證失敗：檔案已經刪除，超過 ttl_seconds 後清掉紀錄。
        - 上傳中：由串流上傳自行檢查時限並中止（避免刪除仍開啟中的檔案）。
        """
        now = time.time()
        with self._lock:
            pending = self._pending
            if pending is None:
                return False
            expired = pending.state in (STATE_AWAITING_KEY, STATE_VERIFIED) and now > pending.deadline
            stale = pending.state == STATE_INVALID and pending.finished_at and now - pending.finished_at > self.ttl_seconds
            if expired or stale:
                if expired:
                    reason = EXPIRED_KEY if pending.state == STATE_AWAITING_KEY else EXPIRED_CONFIRM
                    self.last_expired = {"filename": pending.filename, "at": pending.deadline, "reason": reason}
                    logger.info("✓ 待還原備份 %s 已過期刪除（%s）", pending.filename, reason)
                self._discard_locked()
                return True
        return False

    def _discard_locked(self) -> None:
        if self._pending is not None:
            self._pending.key = None
            self._pending.path.unlink(missing_ok=True)
        self._pending = None
