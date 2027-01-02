"""只有服務帳號能使用的資料夾（config.MFA_SECRETS_DIR）：主金鑰、設定授權碼與帳號鎖檔。

位置在 storage 之外，不進備份。每次使用前都重新檢查資料夾與檔案不是連結、擁有者與權限正確；
任何一項不符就拒絕使用並說明原因，不會自動放寬或修正，避免把已經外洩的金鑰當成安全的繼續用。
"""

import contextlib
import os
import secrets
import stat
from pathlib import Path
from typing import Iterator, Optional

from app import config, persistence

WINDOWS = os.name == "nt"
if WINDOWS:
    from app import windows_acl

# os.open 的旗標：O_NOFOLLOW 讓最後一段是符號連結時直接失敗；Windows 沒有這些旗標，改為開啟前後各檢查一次
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


_READ_REOPENS = 3  # 讀取的檔案在開啟後被刪除或取代時，最多重新開啟幾次


class PrivateDirError(RuntimeError):
    """資料夾或其中的檔案不安全或無法使用；訊息寫明哪一項不符，不含完整路徑。"""


class _GoneError(PrivateDirError):
    """開啟的檔案已經沒有任何名稱（連結數是 0）：在開啟之後被刪除或取代，其他檢查都通過。"""


def path() -> Path:
    return config.MFA_SECRETS_DIR


def exists() -> bool:
    """有這個名稱就算存在，不論是否安全；安全與否由 check() 判斷。"""
    return os.path.lexists(path())


def _account_name(uid: int) -> str:
    import pwd
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _check_posix(info: os.stat_result, label: str, *, directory: bool) -> None:
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise PrivateDirError(f"{label}不是真正的資料夾（可能是符號連結）")
    else:
        if not stat.S_ISREG(info.st_mode):
            raise PrivateDirError(f"{label}不是一般檔案")
        if info.st_nlink > 1:
            raise PrivateDirError(f"{label}有其他硬連結")
    if info.st_uid != os.geteuid():
        raise PrivateDirError(
            f"{label}屬於 {_account_name(info.st_uid)}，但目前以 {_account_name(os.geteuid())} 執行"
        )
    expected = 0o700 if directory else 0o600
    mode = stat.S_IMODE(info.st_mode)
    if mode != expected:
        raise PrivateDirError(f"{label}的權限是 {mode:04o}，必須是 {expected:04o}")
    if not directory and info.st_nlink == 0:
        raise _GoneError(f"{label}在開啟後被刪除或取代")


def _check_windows(target: Path, label: str, *, directory: bool) -> os.stat_result:
    info = os.lstat(target)
    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PrivateDirError(f"{label}是連結或目錄連接點")
    if directory != stat.S_ISDIR(info.st_mode) or not (directory or stat.S_ISREG(info.st_mode)):
        raise PrivateDirError(f"{label}的類型不正確")
    if not directory and info.st_nlink > 1:
        raise PrivateDirError(f"{label}有其他硬連結")
    try:
        problem = windows_acl.problem(target, directory=directory)
    except OSError as exc:
        raise PrivateDirError(f"無法讀取{label}的權限（{exc.strerror or exc}）") from exc
    if problem:
        raise PrivateDirError(f"{label}{problem}")
    if not directory and info.st_nlink == 0:
        raise _GoneError(f"{label}在開啟後被刪除或取代")
    return info


@contextlib.contextmanager
def _opened_dir() -> Iterator[Optional[int]]:
    """檢查過的資料夾。POSIX 回傳目錄的檔案描述元，之後都從它開檔，檢查後被調換也不會用到別的資料夾。"""
    label = "受保護資料夾"
    directory = path()
    fd = None
    try:
        if WINDOWS:
            _check_windows(directory, label, directory=True)
        else:
            _check_posix(os.lstat(directory), label, directory=True)
            fd = os.open(directory, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC)
    except FileNotFoundError as exc:
        raise PrivateDirError(f"找不到{label}，請先啟動一次新版服務") from exc
    except OSError as exc:
        raise PrivateDirError(f"無法使用{label}（{exc.strerror or exc}）") from exc
    try:
        if fd is not None:
            _check_posix(os.fstat(fd), label, directory=True)
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _open(name: str, flags: int, dir_fd: Optional[int]) -> int:
    flags |= _NOFOLLOW | _CLOEXEC | _BINARY
    if dir_fd is None:
        return os.open(path() / name, flags, 0o600)
    return os.open(name, flags, 0o600, dir_fd=dir_fd)


def _check_open_file(fd: int, name: str, label: str) -> None:
    opened = os.fstat(fd)
    if not WINDOWS:
        _check_posix(opened, label, directory=False)
        return
    # Windows：檢查路徑上的檔案，並確認開啟的就是同一個
    named = _check_windows(path() / name, label, directory=False)
    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        raise PrivateDirError(f"{label}在檢查途中被調換")


def ensure() -> None:
    """只由服務啟動時呼叫：沒有資料夾就建立，已經存在就只檢查，不修改。"""
    directory = path()
    try:
        if WINDOWS:
            windows_acl.create_private_directory(directory)
        else:
            os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise PrivateDirError(f"無法建立受保護資料夾（{exc.strerror or exc}）") from exc
    check()


def check() -> None:
    with _opened_dir():
        pass


def problem() -> Optional[str]:
    try:
        check()
    except PrivateDirError as exc:
        return str(exc)
    return None


def open_lock_file(name: str) -> int:
    """開啟（必要時建立）鎖檔，由呼叫端關閉。"""
    label = "帳號鎖檔"
    with _opened_dir() as dir_fd:
        try:
            fd = _open(name, os.O_RDWR | os.O_CREAT, dir_fd)
        except OSError as exc:
            raise PrivateDirError(f"無法開啟{label}（{exc.strerror or exc}）") from exc
        try:
            _check_open_file(fd, name, label)
        except BaseException:
            os.close(fd)
            raise
        return fd


def read_file(name: str, label: str, max_bytes: int = config.MFA_SECRET_FILE_MAX_BYTES) -> Optional[bytes]:
    """讀取檢查過的檔案；不存在時回傳 None。開啟後被刪除或取代時重新開啟，資料夾與檔案都重新檢查。"""
    for _ in range(_READ_REOPENS):
        with contextlib.suppress(_GoneError):
            return _read_once(name, label, max_bytes)
    return _read_once(name, label, max_bytes)


def _read_once(name: str, label: str, max_bytes: int) -> Optional[bytes]:
    with _opened_dir() as dir_fd:
        try:
            fd = _open(name, os.O_RDONLY, dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise PrivateDirError(f"無法開啟{label}，可能是符號連結或權限不足（{exc.strerror or exc}）") from exc
        try:
            _check_open_file(fd, name, label)
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as source:
            content = source.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise PrivateDirError(f"{label}的大小不正確")
        return content


def _write_temp(content: bytes, dir_fd: Optional[int]) -> str:
    name = f"{config.MFA_TEMP_FILE_PREFIX}{secrets.token_hex(8)}"
    fd = _open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, dir_fd)
    try:
        with os.fdopen(fd, "wb") as target:
            if not WINDOWS:
                os.fchmod(target.fileno(), 0o600)  # 不受 umask 影響
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
    except BaseException:
        _unlink(name, dir_fd)
        raise
    return name


def _unlink(name: str, dir_fd: Optional[int]) -> None:
    with contextlib.suppress(FileNotFoundError):
        if dir_fd is None:
            os.unlink(path() / name)
        else:
            os.unlink(name, dir_fd=dir_fd)


def create_file(name: str, content: bytes, label: str) -> bool:
    """建立檔案；已經存在時不覆寫並回傳 False。中途中斷不會留下寫到一半的正式檔案。"""
    with _opened_dir() as dir_fd:
        try:
            temporary = _write_temp(content, dir_fd)
            try:
                if dir_fd is None:
                    os.rename(path() / temporary, path() / name)  # Windows：目標存在時會失敗
                else:
                    os.link(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            finally:
                _unlink(temporary, dir_fd)
            if dir_fd is not None:
                os.fsync(dir_fd)
        except FileExistsError:
            return False
        except OSError as exc:
            raise PrivateDirError(f"無法安全建立{label}（{exc.strerror or exc}）") from exc
        return True


def replace_file(name: str, content: bytes, label: str) -> None:
    with _opened_dir() as dir_fd:
        try:
            temporary = _write_temp(content, dir_fd)
            try:
                if dir_fd is None:
                    persistence.replace(path() / temporary, path() / name)
                else:
                    persistence.replace(temporary, name, dir_fd)
                    os.fsync(dir_fd)
            finally:
                _unlink(temporary, dir_fd)
        except OSError as exc:
            raise PrivateDirError(f"無法寫入{label}（{exc.strerror or exc}）") from exc


def delete_file(name: str) -> None:
    with _opened_dir() as dir_fd:
        try:
            _unlink(name, dir_fd)
            if dir_fd is not None:
                os.fsync(dir_fd)
        except OSError as exc:
            raise PrivateDirError(f"無法刪除受保護資料夾裡的檔案（{exc.strerror or exc}）") from exc


def remove_leftovers() -> None:
    """清除上次中斷留下的暫存檔；必須持有帳號鎖，才不會刪掉別人正在寫的檔案。"""
    with _opened_dir() as dir_fd:
        try:
            for name in os.listdir(path() if dir_fd is None else dir_fd):
                if name.startswith(config.MFA_TEMP_FILE_PREFIX):
                    _unlink(name, dir_fd)
        except OSError as exc:
            raise PrivateDirError(f"無法清除受保護資料夾裡的暫存檔（{exc.strerror or exc}）") from exc
