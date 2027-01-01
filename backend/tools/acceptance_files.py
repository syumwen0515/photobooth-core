"""驗收工具對資料夾與檔案的安全操作：先拿住，再確認，最後才讀寫或刪除。

只確認路徑不夠：確認之後、動作之前，資料夾或檔案可能被換成另一個。所以 POSIX 之後都從開啟的資料夾操作；
Windows 開啟資料夾時不允許別人改名或刪除它，它和所有上層資料夾在這段期間都不能被調換。
"""

import os
import stat
import sys
from pathlib import Path
from typing import Any, BinaryIO, Callable, List, Optional, Tuple

WINDOWS = os.name == "nt"
_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
_REPARSE = 0x400

if WINDOWS:
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


class NotSameError(OSError):
    """開啟的檔案或資料夾不是原本確認的那一個，或不是可以安全使用的種類。"""


Identity = Tuple[int, int]


def identity(info: os.stat_result) -> Identity:
    if not info.st_ino:
        raise NotSameError("這個磁碟沒有檔案識別資料")
    return info.st_dev, info.st_ino


def redirects(info: os.stat_result) -> bool:
    """符號連結、Windows 的目錄連接點、掛載點，以及雲端同步的替代檔。"""
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE)


def _mount(fd: int) -> Any:
    """這個資料夾屬於哪一個掛載。只比 st_dev 看不出同一個磁碟裡的 bind mount，所以 Linux 讀取掛載的編號；讀不到時拋出 NotSameError。"""
    if not sys.platform.startswith("linux"):
        return os.fstat(fd).st_dev
    try:
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as file:
            return next(int(line.split()[1]) for line in file if line.startswith("mnt_id:"))
    except (OSError, ValueError, StopIteration) as error:
        raise NotSameError("無法確認資料夾是不是掛載點") from error


class Held:
    """拿住的資料夾：關閉之前，這裡的操作都是對同一個資料夾。"""

    def __init__(self, path: Path, parent: Optional["Held"] = None) -> None:
        self.path, self.fd, self._handle = path, -1, None
        if WINDOWS:
            # 列出內容的權限才會參與共用檢查；沒有 FILE_SHARE_DELETE，所以不能改名、刪除或調換
            handle = _kernel32.CreateFileW(str(path), 0x1, 0x1 | 0x2, None, 3, 0x02000000 | 0x00200000, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            self._handle = handle
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | _FLAGS
            self.fd = os.open(path.name, flags, dir_fd=parent.fd) if parent else os.open(path, flags)
        try:
            info = os.lstat(path) if WINDOWS else os.fstat(self.fd)
            if redirects(info) or not stat.S_ISDIR(info.st_mode):
                raise NotSameError("不是真正的資料夾")
            self.identity = identity(info)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._handle is not None:
            _kernel32.CloseHandle(self._handle)
            self._handle = None
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> "Held":
        return self

    def __exit__(self, *_details: Any) -> None:
        self.close()

    def at_path(self) -> bool:
        """路徑現在指向的仍然是拿住的這一個。"""
        try:
            return identity(os.lstat(self.path)) == self.identity
        except OSError:
            return False

    # ── 裡面的檔案 ──────────────────────────────────────────

    def _where(self, name: str) -> Any:
        if name != os.path.basename(name) or name in ("", ".", "..") or (WINDOWS and ":" in name):
            raise NotSameError("檔名不能含有路徑")
        return (self.path / name, {}) if WINDOWS else (name, {"dir_fd": self.fd})

    def info(self, name: str) -> os.stat_result:
        """不跟隨連結。"""
        where, options = self._where(name)
        return os.stat(where, follow_symlinks=False, **options)

    def read(self, name: str) -> bytes:
        with self.open(name) as file:
            return file.read()

    def put(self, name: str, content: bytes) -> None:
        """整份寫入：沒有時建立，已經有時只覆寫原本的一般檔案，不跟隨連結。"""
        try:
            file = self.create(name)
        except FileExistsError:
            file = self.open(name, write=True)
        with file:
            file.truncate(0)
            file.write(content)

    def make_folder(self, name: str) -> None:
        """建立只有目前帳號能使用的新資料夾；已經存在時拋出 FileExistsError。"""
        where, options = self._where(name)
        os.mkdir(where, 0o700, **options)

    def exists(self, name: str) -> bool:
        try:
            self.info(name)
            return True
        except FileNotFoundError:
            return False

    def names(self) -> List[str]:
        return os.listdir(self.path if WINDOWS else self.fd)

    def create(self, name: str) -> BinaryIO:
        """建立新檔案；已經有這個名稱（包含連結）時拋出 FileExistsError。只有目前帳號能讀寫。"""
        where, options = self._where(name)
        return os.fdopen(os.open(where, os.O_RDWR | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, **options), "r+b")

    def open(self, name: str, *, write: bool = False, same: Optional[Identity] = None) -> BinaryIO:
        """開啟既有的一般檔案。連結、特殊檔案、有其他硬連結，或不是 same 指定的那一個時拋出 NotSameError；檢查完成之前不會改變內容。"""
        where, options = self._where(name)
        if redirects(self.info(name)):
            raise NotSameError("檔案是連結")
        fd = os.open(where, (os.O_RDWR if write else os.O_RDONLY) | _FLAGS, **options)
        try:
            opened, named = os.fstat(fd), self.info(name)
            if redirects(named) or not stat.S_ISREG(opened.st_mode) or identity(opened) != identity(named):
                raise NotSameError("不是一般檔案，或開啟途中被調換")
            if opened.st_nlink != 1:
                raise NotSameError("檔案有其他硬連結")
            if same is not None and identity(opened) != same:
                raise NotSameError("檔案已經不是原本的那一個")
            return os.fdopen(fd, "r+b" if write else "rb")
        except BaseException:
            os.close(fd)
            raise

    def created(self, name: str, file: BinaryIO) -> Identity:
        """剛由 create() 建立的檔案的識別資料：取自開啟的檔案，再確認名稱仍然指向它。"""
        found = identity(os.fstat(file.fileno()))
        if identity(self.info(name)) != found:
            raise NotSameError("剛建立的檔案被調換")
        return found

    def rename_new(self, old: str, new: str, same: Identity) -> None:
        """改名；只改 same 指定的那一個檔案，新名稱已經存在時拋出 FileExistsError，不覆寫。"""
        if identity(self.info(old)) != same:
            raise NotSameError("要改名的檔案已經不是原本的那一個")
        (source, options), (target, _options) = self._where(old), self._where(new)
        if WINDOWS:
            os.rename(source, target)
        else:
            os.link(source, target, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            if not identity(self.info(new)) == identity(self.info(old)) == same:  # 有任何一個不是它：兩個名稱都留著
                raise NotSameError("改名途中檔案被調換")
            os.unlink(source, **options)
        if identity(self.info(new)) != same:
            raise NotSameError("改名途中檔案被調換")

    def unlink(self, name: str) -> None:
        where, options = self._where(name)
        os.unlink(where, **options)

    def remove_child(self, name: str, same: Identity) -> None:
        """刪除裡面的空資料夾；必須是 same 指定的那一個。"""
        where, options = self._where(name)
        if identity(self.info(name)) != same:
            raise NotSameError("資料夾已經不是原本的那一個")
        os.rmdir(where, **options)

    def empty(self, keep: str = "") -> List[str]:
        """刪除裡面的全部內容，除了 keep；連結與目錄連接點只移除本身，不會進去。回傳沒有刪掉的錯誤種類。"""
        errors = []
        for name in self.names():
            if name == keep:
                continue
            try:
                info = self.info(name)
                if stat.S_ISDIR(info.st_mode) and not redirects(info):
                    self._remove_tree(name)
                elif WINDOWS and redirects(info) and info.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                    os.rmdir(self.path / name)
                else:
                    self.unlink(name)
            except OSError as error:
                errors.append(type(error).__name__)
        return errors

    def require_same_mount(self, child: "Held") -> None:
        if not WINDOWS and _mount(child.fd) != _mount(self.fd):
            raise NotSameError("裡面有掛載點，沒有進去")

    def _remove_tree(self, name: str) -> None:
        """每一層都先拿住再刪除。掛載點裡面是別處的資料，不能進去；Windows 的掛載點是重新解析點，不會走到這裡。"""
        with Held(self.path / name, self) as child:
            self.require_same_mount(child)
            if errors := child.empty():
                raise NotSameError("、".join(errors))
            same = child.identity
        self.remove_child(name, same)


def write_all(file: BinaryIO, content: bytes, chunk: int, before: Callable[[int], None], after: Callable[[int], None] = lambda _size: None) -> None:
    """分段寫入；每一段寫入之前呼叫 before(大小)，它可以拋出例外停止。"""
    for start in range(0, len(content), chunk):
        part = content[start:start + chunk]
        before(len(part))
        file.write(part)
        file.flush()
        after(len(part))
