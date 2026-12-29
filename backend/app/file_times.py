"""檔案「最後一次有任何改變」的時間。

FTP 與複製工具常把修改時間設回原值，一般不會動到改變時間：寫入內容、換上另一個檔案或修改屬性時，由檔案系統更新。
所以大小與修改時間都相同、內容卻不同的檔案，通常靠它看得出來。它也會因為無關內容的動作改變，不同時要再核對內容。

它是線索，不是保證：Windows 的程式可以用系統 API 直接設定 ChangeTime；調整系統時鐘、直接改寫磁碟，
或檔案系統的時間刻度太粗時，兩個平台都可能看不出改變。

Linux 是 st_ctime。Windows 的 st_ctime 是建立時間，要另外向檔案系統查詢；查不到時是 0，等於只比對大小與修改時間。
這個磁碟能不能用，由 works_in() 實際試一次。部署前檢查：python -m app.file_times <資料夾>
"""

import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

_PROBE_WAIT_SECONDS = 0.05  # 比 NTFS、ext4、XFS 的刻度長得多；1 到 2 秒才有一格的檔案系統會判定為不能用

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _READ_ATTRIBUTES = 0x80
    _SHARE_ALL = 0x7
    _OPEN_EXISTING = 3
    _ALLOW_FOLDERS = 0x02000000
    _FILE_BASIC_INFO = 0
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _BasicInfo(ctypes.Structure):
        _fields_ = [("created", ctypes.c_longlong), ("accessed", ctypes.c_longlong), ("written", ctypes.c_longlong),
                    ("changed", ctypes.c_longlong), ("attributes", wintypes.DWORD)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def changed_at(path: Path, info: os.stat_result) -> int:
        handle = _kernel32.CreateFileW(str(path), _READ_ATTRIBUTES, _SHARE_ALL, None, _OPEN_EXISTING, _ALLOW_FOLDERS, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            basic = _BasicInfo()
            if not _kernel32.GetFileInformationByHandleEx(handle, _FILE_BASIC_INFO, ctypes.byref(basic), ctypes.sizeof(basic)):
                return 0
            return basic.changed
        finally:
            _kernel32.CloseHandle(handle)
else:
    def changed_at(path: Path, info: os.stat_result) -> int:
        return info.st_ctime_ns


def works_in(folder: Path) -> Optional[bool]:
    """改寫檔案、再把修改時間設回原值，看改變時間有沒有前進。資料夾不能寫入時是 None。"""
    try:
        with tempfile.TemporaryDirectory(prefix=".change-time-", dir=folder) as work:
            probe = Path(work) / "probe"
            probe.write_bytes(b"1")
            before = probe.stat()
            first = changed_at(probe, before)
            time.sleep(_PROBE_WAIT_SECONDS)
            probe.write_bytes(b"2")
            os.utime(probe, ns=(before.st_atime_ns, before.st_mtime_ns))
            return changed_at(probe, probe.stat()) > first > 0
    except OSError:
        return None


if __name__ == "__main__":
    result = works_in(Path(sys.argv[1])) if len(sys.argv) == 2 else None
    sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]  # 非中文的命令列視窗也看得到前面的英文
    print({True: "OK 可以使用", False: "UNRELIABLE 不能使用：同大小、同修改時間的替換看不出來",
           None: "CANNOT CHECK 無法檢查：請指定可以寫入的資料夾"}[result])
    sys.exit(0 if result else 1)
