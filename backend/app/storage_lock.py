"""storage 的使用權：網站服務、指令列備份與還原、清除資料共用同一個鎖，同一時間只有一個程序能取得。

- 服務在動到 storage 之前取得，直到程序結束才由作業系統釋放；第二個服務、第二個 worker 與指令列工具都取不到。
- 指令列工具在寫入任何檔案之前取得，全部完成才釋放；期間服務不能啟動。
- 後台的備份、還原與系統重置在服務裡執行，服務已經持有，不可也不需要再取得一次。

判斷依據是作業系統的檔案鎖，不是「檔案存在」或程序編號：程序當掉、被強制結束或斷電後不會留下鎖。
鎖檔裡的程序編號只用來寫說明。鎖檔放在 storage 的上一層：還原會整個替換 storage，上一層不變；位置只由 storage
的實際路徑決定，不受 MFA_SECRETS_DIR、埠與命令列影響。鎖檔用完不刪除，否則兩個程序可能各自鎖住不同的檔案。

取得順序固定：storage 使用權 → 帳號鎖（account_lock）→ 撤銷鎖（auth.revocations）。
可以和服務同時執行的伺服器指令（settings_cli）不取得這個鎖。
"""

import contextlib
import errno
import json
import os
import stat
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from app import config

SERVICE = "service"
RESTORE = "restore"
BACKUP = "backup"
CLEAR = "clear"
DOWNGRADE = "downgrade"
_OFFLINE = {RESTORE: "還原", BACKUP: "備份", CLEAR: "清除資料", DOWNGRADE: "退版準備"}  # 指令列工具：服務停止時才能執行

_BUSY_ERRORS = {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK}

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> None:
        # 鎖住內容之後的位置：Windows 不能讀取被鎖住的範圍，前面的說明要讓別的程序讀得到
        os.lseek(fd, config.STORAGE_LOCK_INFO_BYTES, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class StorageLockError(RuntimeError):
    """沒有取得使用權，這次操作沒有執行；訊息寫明原因與處理方式。"""


def lock_file(storage_dir: Path) -> Path:
    storage_dir = storage_dir.resolve()
    return storage_dir.with_name(f".{storage_dir.name}{config.STORAGE_LOCK_SUFFIX}")


def restore_journal(storage_dir: Path) -> Path:
    """替換 storage 期間才存在的紀錄；沒有還原在進行時還存在，代表上次中斷後還沒有處理。"""
    storage_dir = storage_dir.resolve()
    return storage_dir.with_name(f".{storage_dir.name}{config.RESTORE_JOURNAL_SUFFIX}")


def restore_unfinished(storage_dir: Path) -> bool:
    """上次還原是否還沒有處理完；無法確認時當成還沒有。"""
    try:
        record = json.loads(restore_journal(storage_dir).read_bytes())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return not (isinstance(record, dict) and "settled" in record)


def _cannot_confirm(path: Path, reason: str) -> StorageLockError:
    return StorageLockError(
        f"無法確認 storage 是否正在使用，沒有繼續執行：{reason}。鎖檔位置：{path}。"
        "請確認這個資料夾存在，而且執行服務的帳號可以讀寫"
    )


def _open(path: Path, storage_dir: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT
    for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_BINARY", "O_NOINHERIT"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise _cannot_confirm(path, f"無法開啟鎖檔（{exc.strerror or exc}）") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _cannot_confirm(path, "鎖檔不是一般檔案，或有其他硬連結")
        if os.name != "nt" and os.geteuid() == 0 and storage_dir.exists():
            owner = storage_dir.stat()
            if info.st_uid != owner.st_uid:  # 以 root 執行指令時建立的：交給服務帳號，否則服務之後打不開
                os.fchown(fd, owner.st_uid, owner.st_gid)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _still_in_place(fd: int, path: Path) -> bool:
    """鎖住的就是目前路徑上的檔案；有人剛好刪掉重建時要重新取得。"""
    try:
        return os.path.samestat(os.fstat(fd), os.lstat(path))
    except FileNotFoundError:
        return False


def _describe(fd: int, role: str) -> None:
    content = json.dumps({"role": role, "pid": os.getpid(), "since": datetime.now().isoformat(" ", "seconds")}).encode("ascii")
    with contextlib.suppress(OSError):  # 只是說明；鎖已經取得，磁碟已滿也不影響
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, content.ljust(config.STORAGE_LOCK_INFO_BYTES))


def _holder(fd: int) -> tuple:
    """別的程序寫的說明：(用途, 給人看的文字)。可能剛好還沒寫，所以只用在訊息裡。"""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        info = json.loads(os.read(fd, config.STORAGE_LOCK_INFO_BYTES))
        return info["role"], f"（程序 {int(info['pid'])}，{str(info['since'])[:19]} 開始）"
    except (OSError, ValueError, KeyError, TypeError):
        return None, ""


def _busy(fd: int, role: str) -> StorageLockError:
    holder, detail = _holder(fd)
    working = _OFFLINE.get(holder)
    if role == SERVICE:
        if working:
            return StorageLockError(f"指令列{working}正在進行{detail}，服務沒有啟動。請等{working}完成後再啟動")
        return StorageLockError(
            f"同一份 storage 已經有網站服務在執行{detail}，這個程序沒有啟動。只能有一個服務程序："
            "不可使用 --workers 或 WEB_CONCURRENCY 開多個 worker，換一個埠也不行。請先停止原本的服務"
        )
    if working:
        return StorageLockError(f"另一個{working}正在進行{detail}，請等它完成")
    instead = {
        RESTORE: "，或改用後台「系統 → 備份與還原」，不必停止服務",
        BACKUP: "，或改用後台「系統 → 備份與還原」建立備份，不必停止服務",
        CLEAR: "，或改用後台「系統 → 系統重置」",
        DOWNGRADE: "",
    }[role]
    return StorageLockError(
        f"網站服務正在使用這份資料{detail}，沒有{_OFFLINE[role]}。請先停止服務（Linux：sudo systemctl stop photobooth；"
        f"Windows：關閉 start.bat 的視窗或停止服務）{instead}"
    )


def _acquire(storage_dir: Path, role: str) -> int:
    storage_dir = storage_dir.resolve()
    path = lock_file(storage_dir)
    # 剛被結束的程序，作業系統可能要一點時間才釋放它的鎖
    deadline = time.monotonic() + config.STORAGE_LOCK_TIMEOUT_SECONDS
    while True:
        fd = _open(path, storage_dir)
        try:
            _try_lock(fd)
            if _still_in_place(fd, path):
                _describe(fd, role)
                return fd
            busy: Optional[StorageLockError] = _cannot_confirm(path, "鎖檔一直被刪除重建")
        except OSError as exc:
            if exc.errno not in _BUSY_ERRORS:
                os.close(fd)
                raise _cannot_confirm(path, f"這個磁碟不能使用檔案鎖（{exc.strerror or exc}）") from exc
            busy = _busy(fd, role)
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        if time.monotonic() >= deadline:
            raise busy
        time.sleep(config.STORAGE_LOCK_POLL_SECONDS)


@contextlib.contextmanager
def hold(storage_dir: Path, role: str) -> Iterator[None]:
    fd = _acquire(storage_dir, role)
    try:
        yield
    finally:
        os.close(fd)  # 關閉時由作業系統釋放


def require_known_service(storage_dir: Path, service_stopped: bool, action: str) -> None:
    """舊版服務不會登記使用權：這份資料還沒有由目前版本啟動過時，要由人確認服務已經停止。"""
    if service_stopped or not (storage_dir / config.ACCOUNTS_FILE.name).exists() or lock_file(storage_dir).exists():
        return
    raise StorageLockError(
        f"這份資料還沒有由目前版本的服務啟動過。舊版服務不會登記使用權，無法得知它是否正在執行，所以沒有{action}。"
        "請先停止服務，確認已經停止後，加上 --service-stopped 再執行一次"
    )


# ── 網站服務 ────────────────────────────────────────────────

_service_fd: Optional[int] = None
_service_file: Optional[Path] = None
_serving = False


@contextlib.contextmanager
def hold_for_service(storage_dir: Path) -> Iterator[None]:
    """服務啟動到關閉期間使用。關閉後不主動釋放：背景執行緒可能還在寫檔案，等程序結束才真正安全。

    同一個程序再次啟動服務（測試會這樣做）時沿用已經持有的鎖。
    """
    global _service_fd, _service_file, _serving
    if _serving:
        raise StorageLockError("這個程序裡已經有一份服務在執行")
    path = lock_file(storage_dir)
    if _service_fd is None or _service_file != path or not _still_in_place(_service_fd, path):
        previous, _service_fd = _service_fd, None
        if previous is not None:
            os.close(previous)
        _service_fd, _service_file = _acquire(storage_dir, SERVICE), path
    _serving = True
    try:
        yield
    finally:
        _serving = False


def service_problem() -> Optional[str]:
    """服務執行中定期檢查：鎖檔被刪除或換掉後，別的程序就不會被擋下。"""
    if _service_fd is None or _service_file is None:
        return None
    try:
        if _still_in_place(_service_fd, _service_file):
            return None
    except OSError as exc:
        return f"無法確認 storage 的鎖檔 {_service_file} 是否還在（{exc.strerror or exc}），請檢查這個資料夾與磁碟"
    return f"storage 的鎖檔 {_service_file} 被刪除或換掉了，已無法阻止重複啟動或指令列還原。請盡快重新啟動服務"
