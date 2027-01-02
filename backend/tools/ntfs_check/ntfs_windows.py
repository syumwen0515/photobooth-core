"""NTFS 驗證工具使用的 Windows 功能。只讀取系統狀態；會改變的只有工具自己建立的虛擬磁碟與它的內容。"""

import ctypes
import json
import os
import shutil
import subprocess
from ctypes import wintypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

GENERIC_READ, OPEN_EXISTING = 0x80000000, 3
COMPRESSED, SPARSE, ENCRYPTED, REPARSE = 0x800, 0x200, 0x4000, 0x400
FILE_BACKED_VIRTUAL = ("File Backed Virtual", "15")
_INVALID = ctypes.c_void_p(-1).value

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_kernel32.CreateFileW.restype = wintypes.HANDLE
_kernel32.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
_kernel32.GetCompressedFileSizeW.restype = wintypes.DWORD
_kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetFileAttributesW.restype = wintypes.DWORD
_kernel32.GetVolumeInformationW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
_kernel32.GetLogicalDrives.restype = wintypes.DWORD
_kernel32.GetDiskFreeSpaceW.argtypes = [wintypes.LPCWSTR] + [ctypes.POINTER(wintypes.DWORD)] * 4


def powershell(command: str, timeout: float = 120) -> Any:
    """執行固定的查詢並讀回 JSON；沒有輸出時是 None。失敗時拋出 OSError。"""
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command],
        capture_output=True, timeout=timeout, encoding="utf-8", errors="replace")
    if done.returncode:
        raise OSError(f"PowerShell 查詢失敗：{done.stderr.strip()[:300]}")
    return json.loads(done.stdout) if done.stdout.strip() else None


def is_admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def system_drive() -> str:
    return os.environ["SystemDrive"][0].upper()


def free_letter() -> str:
    used = _kernel32.GetLogicalDrives()
    for letter in "TUVWXYZSRQPONM":
        if not used & 1 << ord(letter) - ord("A"):
            return letter
    raise OSError("沒有可以使用的磁碟機代號")


def volume(letter: str) -> Dict[str, Any]:
    """磁碟區的名稱、檔案系統與序號；不存在時拋出 OSError。序號只用來比對，不寫進報告。"""
    label, system = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
    serial, longest, flags = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
    root = f"{letter}:\\"
    if not _kernel32.GetVolumeInformationW(root, label, 261, serial, longest, flags, system, 261):
        raise ctypes.WinError(ctypes.get_last_error())
    sectors, size, free, total = (wintypes.DWORD() for _ in range(4))
    if not _kernel32.GetDiskFreeSpaceW(root, sectors, size, free, total):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"label": label.value, "file_system": system.value, "serial": serial.value, "total": shutil.disk_usage(root).total,
            "sector": size.value, "cluster": sectors.value * size.value}


def disk(letter: str) -> Dict[str, Any]:
    """這個代號背後的實體或虛擬磁碟。"""
    return powershell(
        f"Get-Partition -DriveLetter {letter} | Get-Disk | Select-Object @{{n='bus';e={{[string]$_.BusType}}}}, "
        "@{n='location';e={[string]$_.Location}}, @{n='boot';e={[bool]$_.IsBoot}}, @{n='system';e={[bool]$_.IsSystem}}, "
        "@{n='size';e={[long]$_.Size}}, @{n='style';e={[string]$_.PartitionStyle}} | ConvertTo-Json")


def product_services() -> List[str]:
    found = powershell("@(Get-Service | Where-Object { $_.Name -match 'photobooth' -or $_.DisplayName -match 'photobooth' } "
                       "| ForEach-Object { $_.Name }) | ConvertTo-Json")
    return [found] if isinstance(found, str) else list(found or [])


def diskpart(lines: List[str], script: Path) -> None:
    script.write_text("\n".join(lines) + "\n", encoding="mbcs")
    try:
        done = subprocess.run(["diskpart", "/s", str(script)], capture_output=True, timeout=600)
    finally:
        script.unlink(missing_ok=True)
    if done.returncode:
        raise OSError(f"diskpart 失敗（{done.returncode}）：{done.stdout.decode('oem', 'replace').strip()[-300:]}")


def attributes(path: Path) -> int:
    value = _kernel32.GetFileAttributesW(str(path))
    if value == 0xFFFFFFFF:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def allocated(path: Path) -> int:
    """實際配置的位元組數；壓縮或稀疏的檔案會比較小。"""
    high = wintypes.DWORD()
    ctypes.set_last_error(0)
    low = _kernel32.GetCompressedFileSizeW(str(path), high)
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    return (high.value << 32) + low


def open_shared(path: str, share: int) -> int:
    """以指定的共用方式開啟；程序結束時由作業系統關閉。"""
    handle = _kernel32.CreateFileW(path, GENERIC_READ, share, None, OPEN_EXISTING, 0, None)
    if handle == _INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def defender() -> Dict[str, Any]:
    """防毒狀態；只查詢，不改變設定。"""
    try:
        return powershell("Get-MpComputerStatus | Select-Object @{n='enabled';e={[bool]$_.AntivirusEnabled}}, "
                          "@{n='real_time';e={[bool]$_.RealTimeProtectionEnabled}} | ConvertTo-Json") or {}
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"enabled": None, "real_time": None, "problem": type(exc).__name__}


def scanner() -> Optional[Path]:
    path = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Windows Defender" / "MpCmdRun.exe"
    return path if path.exists() else None


def bitlocker(letter: str) -> Optional[str]:
    """On、Off；查不到時是 None。"""
    try:
        return powershell(f"Get-BitLockerVolume -MountPoint '{letter}:' | ForEach-Object {{ [string]$_.ProtectionStatus }} | ConvertTo-Json")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def create_shadow(letter: str) -> str:
    found = powershell(f"$r = Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create -Arguments @{{Volume='{letter}:\\'; Context='ClientAccessible'}}; "
                       "@{code=$r.ReturnValue; id=[string]$r.ShadowID} | ConvertTo-Json")
    if found["code"]:
        raise OSError(f"無法建立陰影複製（代碼 {found['code']}）")
    return found["id"]


def shadow_exists(shadow: str) -> bool:
    return bool(powershell(f"@(Get-CimInstance Win32_ShadowCopy | Where-Object {{ $_.ID -eq '{shadow}' }}).Count | ConvertTo-Json"))


def delete_shadow(shadow: str) -> None:
    powershell(f"Get-CimInstance Win32_ShadowCopy | Where-Object {{ $_.ID -eq '{shadow}' }} | Remove-CimInstance")


def account() -> Tuple[str, List[str]]:
    """目前帳號與群組的 SID，只用來判斷種類；不寫進報告。"""
    def sids(what: str) -> List[str]:
        done = subprocess.run(["whoami", what, "/fo", "csv", "/nh"], capture_output=True, timeout=60)
        if done.returncode:
            raise OSError("無法查詢目前帳號的種類")
        return [part for part in done.stdout.decode("mbcs", "replace").replace('"', ",").split(",") if part.startswith("S-1-")]

    return sids("/user")[0], sids("/groups")


def rights(path: Path) -> bytes:
    """完整的權限清單，包含每個帳號可以做什麼。只用來比對有沒有改變，不寫進報告。"""
    return subprocess.run(["icacls", str(path)], capture_output=True, timeout=60, check=True).stdout


def read_outcome(path: str) -> str:
    """denied 只代表權限拒絕；檔案占用、不存在等其他錯誤會分開回報。"""
    try:
        _kernel32.CloseHandle(wintypes.HANDLE(open_shared(path, 7)))
        return "readable"
    except OSError as exc:
        return "denied" if exc.winerror == 5 else f"Windows 錯誤 {exc.winerror}"
