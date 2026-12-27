"""服務當掉時，ngrok 或 cloudflared 可能還在執行，而且服務重開後又能連進來。這裡辨認並結束上次留下的那一個。

程序編號會重複使用，所以同時記住啟動時間；兩者都相同才結束，不會誤傷別的程式。
"""

import os
import signal
import time
from pathlib import Path
from typing import Any, Dict, Optional

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _QUERY_LIMITED = 0x1000
    _STILL_ACTIVE = 259
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4

_WAIT_SECONDS = 5


def _started(pid: int) -> Optional[str]:
    """這個編號的程序何時啟動；沒有在執行或無法得知時是 None。"""
    if os.name == "nt":
        handle = _kernel32.OpenProcess(_QUERY_LIMITED, False, pid)
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            times = [wintypes.FILETIME() for _ in range(4)]
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
                return None
            if not _kernel32.GetProcessTimes(handle, *map(ctypes.byref, times)):
                return None
            return f"{times[0].dwHighDateTime << 32 | times[0].dwLowDateTime}"
        finally:
            _kernel32.CloseHandle(handle)
    try:
        # 程式名稱可以包含空白與括號：從最後一個右括號之後開始數，第 1 欄是狀態，第 20 欄是開機後的啟動時間
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None
    return None if len(fields) < 20 or fields[0] in "ZX" else f"{boot}/{fields[19]}"


def identify(pid: Optional[int]) -> Optional[Dict[str, Any]]:
    started = _started(pid) if pid else None
    return {"pid": pid, "started": started} if started else None


def end(known: Any) -> Optional[bool]:
    """結束 identify() 記住的程序。已經不在執行時回傳 None；結束了是 True，結束不了是 False。"""
    if not isinstance(known, dict) or type(known.get("pid")) is not int or known["pid"] <= 1 or not known.get("started"):
        return None
    pid = known["pid"]

    def alive() -> bool:
        return _started(pid) == known["started"]

    if not alive():
        return None
    for sent in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            os.kill(pid, sent)  # Windows：等同 TerminateProcess
        except OSError:
            return False if alive() else True
        deadline = time.monotonic() + _WAIT_SECONDS
        while time.monotonic() < deadline:
            if not alive():
                return True
            time.sleep(0.05)
    return False
