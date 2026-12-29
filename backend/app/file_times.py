"""檔案「最後一次有任何改變」的時間。

修改時間可以由程式自己設定（FTP 保留原時間、複製工具），改變時間不行：寫入內容、換上另一個檔案或修改屬性都會更新。
所以大小與修改時間都相同、內容卻不同的檔案，靠它看得出來。它也會因為無關內容的動作改變，不同時要再核對內容。

Linux 是 st_ctime。Windows 的 st_ctime 是建立時間，要另外向檔案系統查詢；不支援的檔案系統（例如 exFAT）一律是 0，
等於只比對大小與修改時間。
"""

import os
from pathlib import Path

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
