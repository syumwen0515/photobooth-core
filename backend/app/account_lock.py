"""帳號檔的跨程序鎖：網站服務與伺服器指令共用，改帳號的「讀取、檢查、寫回」都在鎖內完成。

鎖檔放在 storage 之外（private_dir），還原備份整個替換 storage 時仍然有效。
程序結束或當掉時由作業系統釋放。同一個鎖不可重複取得：會等到逾時後失敗，不會默默放行。

受保護資料夾還不存在時沒有鎖檔可用：由 hold_creation() 讓「建立資料夾」與「還原備份」互斥。
沒有這個資料夾就取不到帳號鎖，任何程序都不能改帳號，所以擋住建立資料夾就等於擋住所有變更。
"""

import contextlib
import os
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

from app import config, private_dir

if os.name == "nt":
    import msvcrt

    from app import windows_acl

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
                time.sleep(config.ACCOUNT_LOCK_POLL_SECONDS)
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


@contextlib.contextmanager
def hold_if_usable() -> Iterator[None]:
    """寫入 storage、但不能因為受保護資料夾有問題就停擺的操作使用（救援指令、處理中斷的還原）。

    資料夾還不存在時改為擋住建立，和還原相同；資料夾有問題時沒有鎖可用，但這時還原也會拒絕替換 storage。
    """
    if not private_dir.exists():
        with hold_creation():
            if not private_dir.exists():
                yield
                return
    if private_dir.problem() is not None:
        yield
        return
    with hold():
        yield


def _open_creation_lock(directory: Path) -> int:
    """在受保護資料夾的上一層取得鎖並回傳檔案描述元；別人持有時拋出 OSError。結束後不留下檔案。"""
    if os.name == "nt":
        return windows_acl.open_exclusive(directory.with_name(directory.name + config.MFA_CREATION_LOCK_SUFFIX))
    fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _try_lock(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def hold_creation() -> Iterator[None]:
    """受保護資料夾不存在時使用；取得後呼叫端必須再確認一次它仍不存在。會等待，不可在事件迴圈中直接呼叫。"""
    directory = private_dir.path()
    deadline = time.monotonic() + config.ACCOUNT_LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fd = _open_creation_lock(directory)
            break
        except FileNotFoundError as exc:
            raise AccountLockError("受保護資料夾的上一層資料夾不存在，請先建立") from exc
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise AccountLockError(
                    "無法確認受保護資料夾沒有正在被其他程式建立"
                    f"（{exc.strerror or exc}）；請確認服務啟動與還原沒有同時進行，且上一層資料夾可以讀取"
                ) from exc
            time.sleep(config.ACCOUNT_LOCK_POLL_SECONDS)
    try:
        yield
    finally:
        os.close(fd)  # 關閉時由作業系統釋放
