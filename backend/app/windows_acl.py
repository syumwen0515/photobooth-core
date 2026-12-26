"""Windows 檔案權限（ACL）：建立只有服務帳號、SYSTEM 與系統管理員能使用的資料夾，並讀回實際權限檢查。

以 Windows 內建的 advapi32 完成，不需要額外套件。只在 Windows 上載入。
"""

import ctypes
import msvcrt
import os
import re
from ctypes import wintypes
from pathlib import Path
from typing import List, NamedTuple, Optional

SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_SE_FILE_OBJECT = 1
_OWNER_AND_DACL = 0x1 | 0x4
_SDDL_REVISION = 1
_READ_AND_DELETE = 0x80000000 | 0x00010000
_OPEN_ALWAYS = 4
_DELETE_ON_CLOSE = 0x04000000 | 0x00200000  # 關閉時刪除；是連結時開啟連結本身
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", wintypes.LPVOID), ("bInheritHandle", wintypes.BOOL)]


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]


_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.LocalFree.argtypes = [wintypes.LPVOID]
_kernel32.LocalFree.restype = wintypes.LPVOID
_kernel32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_SecurityAttributes)]
_kernel32.CreateDirectoryW.restype = wintypes.BOOL
_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = wintypes.HANDLE
_advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
_advapi32.OpenProcessToken.restype = wintypes.BOOL
_advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
]
_advapi32.GetTokenInformation.restype = wintypes.BOOL
_advapi32.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID)]
_advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
_advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID)]
_advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.ULONG),
]
_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
    wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.ULONG),
]
_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
_advapi32.GetNamedSecurityInfoW.argtypes = [
    wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
    wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID),
]
_advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD


def _require(result: int) -> None:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def _take_string(pointer: wintypes.LPVOID) -> str:
    try:
        return ctypes.wstring_at(pointer.value)
    finally:
        _kernel32.LocalFree(pointer)


def _sid_text(sid: int) -> str:
    text = wintypes.LPVOID()
    _require(_advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)))
    return _take_string(text)


def _full_sid(sid: str) -> str:
    """SDDL 會把常見帳號縮寫成兩個字母（例如 SY），統一轉成 S-1-… 再比較。"""
    if sid.startswith("S-1-"):
        return sid
    binary = wintypes.LPVOID()
    _require(_advapi32.ConvertStringSidToSidW(sid, ctypes.byref(binary)))
    try:
        return _sid_text(binary.value)
    finally:
        _kernel32.LocalFree(binary)


def current_user_sid() -> str:
    token = wintypes.HANDLE()
    _require(_advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)))
    try:
        size = wintypes.DWORD()
        _advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        _require(_advapi32.GetTokenInformation(token, _TOKEN_USER, buffer, size, ctypes.byref(size)))
        return _sid_text(ctypes.cast(buffer, ctypes.POINTER(_SidAndAttributes)).contents.Sid)
    finally:
        _kernel32.CloseHandle(token)


def create_private_directory(path: Path) -> None:
    """建立時就帶上權限並切斷繼承，沒有「先建立、再收緊權限」的空檔。已存在時拋出 FileExistsError。"""
    aces = "".join(f"(A;OICI;FA;;;{sid})" for sid in dict.fromkeys((SYSTEM_SID, ADMINISTRATORS_SID, current_user_sid())))
    descriptor = wintypes.LPVOID()
    _require(_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"D:P{aces}", _SDDL_REVISION, ctypes.byref(descriptor), None,
    ))
    try:
        attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        _require(_kernel32.CreateDirectoryW(str(path), ctypes.byref(attributes)))
    finally:
        _kernel32.LocalFree(descriptor)


def open_exclusive(path: Path) -> int:
    """開啟（必要時建立）不與任何人共用的檔案，關閉或程序結束時自動刪除；別人開著時拋出 OSError。"""
    handle = _kernel32.CreateFileW(str(path), _READ_AND_DELETE, 0, None, _OPEN_ALWAYS, _DELETE_ON_CLOSE, None)
    if handle in (None, _INVALID_HANDLE):
        raise ctypes.WinError(ctypes.get_last_error())
    return msvcrt.open_osfhandle(handle, os.O_RDONLY)


class Security(NamedTuple):
    owner: str
    inherits: bool          # 是否還會從上一層資料夾繼承權限
    entries: List[tuple]    # (類型, 帳號 SID)；類型 A 為允許


def read(path: Path) -> Security:
    descriptor = wintypes.LPVOID()
    error = _advapi32.GetNamedSecurityInfoW(
        str(path), _SE_FILE_OBJECT, _OWNER_AND_DACL, None, None, None, None, ctypes.byref(descriptor),
    )
    if error:
        raise ctypes.WinError(error)
    try:
        text = wintypes.LPVOID()
        _require(_advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, _SDDL_REVISION, _OWNER_AND_DACL, ctypes.byref(text), None,
        ))
        sddl = _take_string(text)
    finally:
        _kernel32.LocalFree(descriptor)
    parsed = re.fullmatch(r"O:(S-1-[0-9-]+|[A-Z]{2})(?:D:([A-Z_]*)((?:\([^()]*\))*))?", sddl)
    if parsed is None:
        raise OSError(None, "看不懂的權限格式")
    owner, flags, aces = parsed.groups()
    entries = []
    for ace in re.findall(r"\(([^()]*)\)", aces or ""):
        fields = ace.split(";")
        entries.append((fields[0], _full_sid(fields[5])))
    return Security(_full_sid(owner), "P" not in (flags or "").replace("NO_ACCESS_CONTROL", ""), entries)


def problem(path: Path, *, directory: bool) -> Optional[str]:
    """權限不符合要求時說明原因；符合時回傳 None。"""
    allowed = {SYSTEM_SID, ADMINISTRATORS_SID, current_user_sid()}
    security = read(path)
    if security.owner not in allowed:
        return f"屬於其他帳號（{security.owner}），請以執行服務的 Windows 帳號執行"
    if directory and security.inherits:
        return "會繼承上一層資料夾的權限"
    if not security.entries:
        return "沒有設定權限，所有人都能使用"
    for kind, sid in security.entries:
        if kind != "A":
            return "含有無法判斷的權限項目"
        if sid not in allowed:
            return f"允許其他帳號使用（{sid}）"
    return None
