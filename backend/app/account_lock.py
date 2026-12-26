"""帳號檔的跨程序鎖：網站服務與伺服器指令共用，改帳號的「讀取、檢查、寫回」都在鎖內完成。

鎖檔放在 storage 之外（private_dir），還原備份整個替換 storage 時仍然有效。
程序結束或當掉時由作業系統釋放。同一個鎖不可重複取得：會等到逾時後失敗，不會默默放行。
"""

import contextlib
import os
import threading
import time
from typing import Iterator, Optional

from app import config, private_dir

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

_POLL_SECONDS = 0.02
_process_lock = threading.Lock()


class AccountLockError(RuntimeError):
    """取不到鎖，這次操作沒有執行。"""


def acquire(timeout: Optional[float] = None) -> int:
    """取得鎖並回傳要交給 release() 的值。會等待，不可在事件迴圈中直接呼叫。"""
    deadline = time.monotonic() + (config.ACCOUNT_LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
    if not _process_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise AccountLockError("帳號資料正在被其他操作使用，請稍後再試")
    fd = None
    try:
        fd = private_dir.open_lock_file(config.MFA_LOCK_FILE_NAME)
        while True:
            try:
                _try_lock(fd)
                return fd
            except OSError:
                if time.monotonic() >= deadline:
                    raise AccountLockError("帳號資料正在被其他程式使用，請稍後再試") from None
                time.sleep(_POLL_SECONDS)
    except BaseException:
        if fd is not None:
            os.close(fd)
        _process_lock.release()
        raise


def release(fd: int) -> None:
    try:
        _unlock(fd)
    finally:
        os.close(fd)
        _process_lock.release()


@contextlib.contextmanager
def hold(timeout: Optional[float] = None) -> Iterator[None]:
    fd = acquire(timeout)
    try:
        yield
    finally:
        release(fd)
