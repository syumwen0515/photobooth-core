"""指令列備份的輸出位置：哪些地方不能用、既有的檔案能不能取代，以及怎麼放上正式檔名。

備份檔與金鑰檔使用同一套規則：
- 預設不取代任何既有的東西；最後一段是連結時也一樣（不跟著連結寫到別處）。
- --overwrite 只能取代完整驗證過的未加密備份；驗證由 backup.py 進行，這裡確認放上去時還是同一個檔案。
- 系統使用的資料夾與檔案一律不能用，即使檔案還不存在。以作業系統判斷是不是同一個位置，
  所以大小寫、連結、掛載點與 Windows 短檔名都不能繞過。
"""

import contextlib
import os
import stat
from pathlib import Path
from typing import List, Optional, Tuple

from app import config, private_dir, storage_lock

Fingerprint = Tuple[int, ...]


def same_place(first: Path, second: Path) -> bool:
    """兩個路徑是不是同一個檔案或資料夾；都還不存在時比較上一層與名稱（不分大小寫，寧可多擋）。"""
    try:
        return os.path.samefile(first, second)
    except (FileNotFoundError, NotADirectoryError):
        if os.path.exists(first) or os.path.exists(second) or first.parent == first or second.parent == second:
            return False
        return first.name.casefold() == second.name.casefold() and same_place(first.parent, second.parent)


def is_inside(path: Path, place: Path) -> bool:
    """path 是不是 place 本身，或在它裡面。"""
    return any(same_place(candidate, place) for candidate in (path, *path.parents))


def _reserved(storage_dir: Path, work_dir: Path) -> List[Tuple[Path, str]]:
    protected = private_dir.path()
    return [
        (work_dir, "還原的暫存資料夾"),
        (storage_lock.lock_file(storage_dir), "storage 的鎖檔"),
        (storage_lock.restore_journal(storage_dir), "還原紀錄"),
        (protected, "受保護資料夾（MFA_SECRETS_DIR）"),
        (protected.with_name(protected.name + config.MFA_CREATION_LOCK_SUFFIX), "受保護資料夾的鎖檔"),
        (config.BACKUP_WORK_DIR, "後台備份的暫存資料夾，啟動服務時會清空"),
        (config.LOG_DIR, "日誌資料夾（LOG_DIR）"),
        (config.INITIAL_ADMIN_PASSWORD_FILE, "初始密碼檔"),
        (config.CLOUDFLARED_BIN_DIR, "cloudflared 的資料夾"),
    ]


def _refuse_windows_name(path: Path) -> None:
    """裝置名稱（NUL、CON）與資料流（檔名:名稱）不是一般檔案。"""
    if os.name != "nt":
        return
    reserved = os.path.isreserved(path) if hasattr(os.path, "isreserved") else path.is_reserved()
    if reserved or ":" in path.name or path.drive.startswith("\\\\.\\"):
        raise ValueError(f"{path} 不是可以使用的檔名")


def resolve(path: Path, storage_dir: Path, work_dir: Path, previous_prefix: str) -> Path:
    """回傳實際位置；不能放備份或金鑰的地方拋出 ValueError。不寫入任何檔案。"""
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"{path} 是連結，請直接指定實際的檔案位置")
    path = path.resolve()
    _refuse_windows_name(path)
    if is_inside(path, storage_dir):
        raise ValueError(f"備份檔與金鑰檔必須儲存在 storage 目錄之外: {path}")
    for place, name in _reserved(storage_dir, work_dir):
        if is_inside(path, place):
            raise ValueError(f"{path} 是系統使用的位置（{name}），請把備份與金鑰放在別處")
    if any(candidate.name.casefold().startswith(previous_prefix.casefold()) and same_place(candidate.parent, storage_dir.parent)
           for candidate in (path, *path.parents)):
        raise ValueError(f"{path} 是系統使用的位置（還原前保留的資料），請把備份與金鑰放在別處")
    if path.is_dir():
        raise ValueError(f"{path} 是資料夾，請指定檔名")
    return path


def fingerprint(info: os.stat_result) -> Fingerprint:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def remove_own(path: Path, own: Optional[os.stat_result]) -> None:
    """只刪除自己建立的那個檔案；同一個名稱已經換成別人的檔案時保留。"""
    with contextlib.suppress(FileNotFoundError):
        if own is not None and os.path.samestat(os.lstat(path), own):
            path.unlink()


def _claim_and_replace(temporary: Path, destination: Path) -> None:
    """不支援硬連結的磁碟（例如 exFAT 隨身碟）：先以「已存在就失敗」的方式占住檔名，再換成寫好的檔案。"""
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        claimed = os.fstat(fd)
    finally:
        os.close(fd)
    try:
        if not os.path.samestat(os.lstat(destination), claimed):
            raise FileExistsError(destination)
        os.replace(temporary, destination)
    except BaseException:
        remove_own(destination, claimed)
        raise


def commit(temporary: Path, destination: Path, replaceable: Optional[Fingerprint] = None) -> None:
    """把寫好的暫存檔放上正式檔名。

    replaceable：驗證過、可以取代的那個檔案；沒有提供時，檔名由作業系統保證沒有被占用。
    """
    if destination.parent.resolve() != destination.parent:
        raise ValueError(f"{destination.parent} 在備份途中被換成別的位置，沒有建立備份")
    if replaceable is not None:
        try:
            info = os.lstat(destination)
        except FileNotFoundError:
            info = None
        if info is None or not stat.S_ISREG(info.st_mode) or fingerprint(info) != replaceable:
            raise ValueError(f"{destination} 在備份途中被改變，不會覆蓋")
        os.replace(temporary, destination)
        return
    try:
        if os.name == "nt":
            os.rename(temporary, destination)  # Windows：目標存在時會失敗
            return
        try:
            os.link(temporary, destination)
        except FileExistsError:
            raise
        except OSError:
            _claim_and_replace(temporary, destination)
    except FileExistsError as exc:
        raise ValueError(f"{destination} 已經存在，不會覆蓋") from exc
