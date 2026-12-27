"""服務當掉時，ngrok 或 cloudflared 可能還在執行，而且服務重開後又能連進來。這裡辨認並結束上次留下的那一個。

程序編號會重複使用，所以同時記住啟動時間；辨認與結束都透過同一個系統參照（Linux 的 pidfd、Windows 的 handle），
中間編號被別的程式拿去用時也不會誤傷。確定已經不在和無法確認是兩回事，無法確認時不可當成已經結束。
"""

import os
import select
import signal
import time
from pathlib import Path
from typing import Any, Dict, Optional

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _TERMINATE, _QUERY_LIMITED, _SYNCHRONIZE = 0x1, 0x1000, 0x100000
    _INVALID_PARAMETER = 87  # OpenProcess：沒有這個編號的程序
    _SECONDS_1601_TO_1970 = 11644473600
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _kernel32.GetTickCount64.restype = ctypes.c_uint64

GONE = "gone"        # 已經不在執行，或這個編號已經是別的程式
ENDED = "ended"      # 還在執行，已經結束它
FAILED = "failed"    # 確定還在執行，但結束不了
UNKNOWN = "unknown"  # 無法確認是否還在執行

_WAIT_SECONDS = 5


# ── Windows ─────────────────────────────────────────────────

def _open(pid: int, access: int) -> Optional[int]:
    """沒有這個程序時是 None；其他原因打不開時拋出 OSError。"""
    handle = _kernel32.OpenProcess(access | _QUERY_LIMITED | _SYNCHRONIZE, False, pid)
    if handle:
        return handle
    code = ctypes.get_last_error()
    if code == _INVALID_PARAMETER:
        return None
    raise ctypes.WinError(code)


def _exited(handle: int, seconds: int = 0) -> bool:
    return _kernel32.WaitForSingleObject(handle, seconds * 1000) == 0


def _created(handle: int) -> Optional[str]:
    if _exited(handle):
        return None
    times = [wintypes.FILETIME() for _ in range(4)]
    if not _kernel32.GetProcessTimes(handle, *map(ctypes.byref, times)):
        raise ctypes.WinError(ctypes.get_last_error())
    return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)


def _before_this_boot(started: str) -> bool:
    boot = time.time() - _kernel32.GetTickCount64() / 1000
    return started.isdigit() and int(started) / 10**7 - _SECONDS_1601_TO_1970 < boot - 120


def _end_windows(pid: int, started: str) -> str:
    try:
        handle = _open(pid, _TERMINATE)
    except OSError:  # 沒有權限：可能是重新開機後用到同一個編號的系統程式
        try:
            return FAILED if _started(pid) == started else GONE
        except OSError:
            return GONE if _before_this_boot(started) else UNKNOWN
    if handle is None:
        return GONE
    try:
        if _created(handle) != started:
            return GONE
        if not _kernel32.TerminateProcess(handle, 1):
            return ENDED if _exited(handle) else FAILED
        return ENDED if _exited(handle, _WAIT_SECONDS) else FAILED
    except OSError:
        return UNKNOWN
    finally:
        _kernel32.CloseHandle(handle)


# ── Linux ───────────────────────────────────────────────────

def _end_linux(pid: int, started: str) -> str:
    try:
        handle = os.pidfd_open(pid)
    except ProcessLookupError:
        return GONE
    except (OSError, AttributeError):  # 核心太舊或不是 Linux：不能保證結束的是同一個，交給 admin 處理
        return FAILED if _started(pid) == started else GONE
    try:
        if _started(pid) != started:
            return GONE
        exited = select.poll()
        exited.register(handle, select.POLLIN)
        for sent in (signal.SIGTERM, signal.SIGKILL):
            try:
                signal.pidfd_send_signal(handle, sent)
            except ProcessLookupError:
                return ENDED
            except PermissionError:
                return FAILED
            if exited.poll(_WAIT_SECONDS * 1000):
                return ENDED
        return FAILED
    finally:
        os.close(handle)


# ── 共用 ────────────────────────────────────────────────────

def _started(pid: int) -> Optional[str]:
    """這個編號的程序何時啟動；沒有在執行時是 None，無法確認時拋出 OSError。"""
    if os.name == "nt":
        handle = _open(pid, 0)
        if handle is None:
            return None
        try:
            return _created(handle)
        finally:
            _kernel32.CloseHandle(handle)
    try:
        # 程式名稱可以包含空白與括號：從最後一個右括號之後開始數，第 1 欄是狀態，第 20 欄是開機後的啟動時間
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        if not Path("/proc/self/stat").exists():
            raise
        return None
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if len(fields) < 20 or not boot:
        raise OSError("無法讀取程序的啟動時間")
    return None if fields[0] in "ZX" else f"{boot}/{fields[19]}"


def identify(pid: Optional[int]) -> Dict[str, Any]:
    """記下來的身分；無法得知啟動時間時 started 是 None，之後只能回報無法確認。"""
    try:
        return {"pid": pid, "started": _started(pid) if pid else None}
    except OSError:
        return {"pid": pid, "started": None}


def _known(record: Any) -> bool:
    return (
        isinstance(record, dict) and type(record.get("pid")) is int and 1 < record["pid"] < 2**31
        and isinstance(record.get("started"), str) and record["started"] != ""
    )


def is_gone(record: Any) -> bool:
    """確定已經不在執行才是 True。"""
    try:
        return _known(record) and _started(record["pid"]) != record["started"]
    except OSError:
        return False


def end(record: Any) -> str:
    """結束 identify() 記住的程序，回傳 GONE、ENDED、FAILED 或 UNKNOWN；沒有記錄（None）時是 GONE。"""
    if record is None:
        return GONE
    if not _known(record):
        return UNKNOWN
    try:
        return (_end_windows if os.name == "nt" else _end_linux)(record["pid"], record["started"])
    except OSError:
        return UNKNOWN
