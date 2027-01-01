"""讀取主機的硬體與資源狀態：只查詢，不修改。讀不到的項目是 None，由呼叫端顯示「無法判斷」。"""

import ctypes
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

WINDOWS = os.name == "nt"
MB = 1024 * 1024

if WINDOWS:
    import winreg
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
            (name, ctypes.c_ulonglong) for name in ("total", "available", "commit_limit", "commit_free", "virtual", "virtual_free", "extended")]

    class _ProcessMemory(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("peak_rss", "rss", "a", "b", "c", "d", "pagefile", "peak_pagefile", "private")]

    class _PageFile(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("reserved", wintypes.DWORD), ("total", ctypes.c_size_t), ("used", ctypes.c_size_t), ("peak", ctypes.c_size_t)]

    _PageFileCallback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.LPVOID, ctypes.POINTER(_PageFile), wintypes.LPCWSTR)
    _kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemoryStatus)]
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessMemory), wintypes.DWORD]
    _kernel32.K32EnumPageFilesW.argtypes = [_PageFileCallback, wintypes.LPVOID]
    _kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    _kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPWSTR, wintypes.DWORD]


def cpu_model() -> Optional[str]:
    try:
        if WINDOWS:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                name = winreg.QueryValueEx(key, "ProcessorNameString")[0]
        else:
            name = next(line.split(":", 1)[1] for line in Path("/proc/cpuinfo").read_text().splitlines() if line.startswith("model name"))
        return " ".join(name.split()) or None
    except (OSError, StopIteration, ValueError):
        return None


def intel_generation(model: str) -> Optional[int]:
    """Intel Core 第幾代；Core Ultra 比第 14 代新，當成 15。不是 Intel Core 或看不出來時是 None。"""
    if "Intel" not in model:
        return None
    if found := re.search(r"(\d{1,2})(?:st|nd|rd|th) Gen", model):
        return int(found[1])
    if re.search(r"Core(?:\(TM\))? Ultra", model):
        return 15
    if found := re.search(r"\bi[3579]-(\d{4,5})", model):  # i5-12400 是第 12 代，i5-1235U 也是，i7-8700 是第 8 代
        digits = found[1]
        return int(digits[:2]) if len(digits) == 5 or digits[0] == "1" else int(digits[0])
    return None


def memory() -> Dict[str, Optional[float]]:
    """單位 MB。commit 是已經承諾的記憶體（實體加分頁檔）。"""
    try:
        if WINDOWS:
            status = _MemoryStatus(dwLength=ctypes.sizeof(_MemoryStatus))
            if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return {}
            total, available = status.total, status.available
            commit, limit = status.commit_limit - status.commit_free, status.commit_limit
        else:
            info = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in Path("/proc/meminfo").read_text().splitlines()}
            total, available, commit, limit = (info[name] for name in ("MemTotal", "MemAvailable", "Committed_AS", "CommitLimit"))
        return {"實體記憶體 MB": round(total / MB), "可用記憶體 MB": round(available / MB), "系統記憶體使用率 %": round(100 * (1 - available / total), 1),
                "已承諾記憶體 MB": round(commit / MB), "承諾上限 MB": round(limit / MB)}
    except (OSError, KeyError, ValueError, IndexError):
        return {}


def page_file() -> Dict[str, float]:
    """真正寫進分頁檔的大小，不是承諾量。沒有分頁檔時都是 0；讀不到時是空的。"""
    try:
        if not WINDOWS:
            info = {line.split(":")[0]: int(line.split()[1]) / 1024 for line in Path("/proc/meminfo").read_text().splitlines()}
            return {"分頁檔大小 MB": round(info["SwapTotal"]), "分頁檔使用 MB": round(info["SwapTotal"] - info["SwapFree"])}
        found: List[Tuple[int, int]] = []

        def visit(_context: Any, item: Any, _name: Any) -> bool:
            found.append((item.contents.total, item.contents.used))
            return True
        if not _kernel32.K32EnumPageFilesW(_PageFileCallback(visit), None):
            return {}
        page = 4096 / MB
        return {"分頁檔大小 MB": round(sum(total for total, _ in found) * page), "分頁檔使用 MB": round(sum(used for _, used in found) * page)}
    except (OSError, KeyError, ValueError, IndexError):
        return {}


class _Process:
    """以最低的查詢權限開啟一個程序；沒有權限或已經結束時拋出 OSError。"""

    def __init__(self, pid: int) -> None:
        self._handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def __enter__(self) -> Any:
        return self._handle

    def __exit__(self, *_details: Any) -> None:
        _kernel32.CloseHandle(self._handle)


def process_memory(pid: Optional[int] = None) -> Optional[float]:
    """一個程序目前占用的實體記憶體（MB）；省略 pid 時是自己。"""
    try:
        if WINDOWS:
            with _Process(pid or os.getpid()) as handle:
                counters = _ProcessMemory(cb=ctypes.sizeof(_ProcessMemory))
                if not _kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                    return None
                return round(counters.rss / MB, 1)
        status = Path(f"/proc/{pid or 'self'}/status").read_text()
        return round(int(re.search(r"VmRSS:\s+(\d+)", status)[1]) / 1024, 1)  # type: ignore[index]
    except (OSError, TypeError, ValueError):
        return None


def process_image(pid: int) -> Optional[Path]:
    """執行中程序的執行檔。"""
    try:
        if not WINDOWS:
            return Path(os.readlink(f"/proc/{pid}/exe"))
        with _Process(pid) as handle:
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            return Path(buffer.value) if _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)) else None
    except OSError:
        return None


_DRIVES = {2: "卸除式磁碟", 3: "本機固定磁碟", 4: "網路磁碟", 5: "光碟", 6: "記憶體磁碟"}


def end_with(parent: int) -> None:
    """parent 結束時，這個程序也立刻結束：量測工具被強制關閉之後，不能留下還在寫入的量測程序。"""
    def wait() -> None:
        if os.name == "nt":
            handle = _kernel32.OpenProcess(0x00100000, False, parent)  # SYNCHRONIZE
            if handle:
                _kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        else:
            while os.getppid() == parent:
                time.sleep(0.5)
        os._exit(1)
    threading.Thread(target=wait, daemon=True).start()


def volume(folder: Path) -> Tuple[Optional[str], Optional[str]]:
    """（磁碟種類, 檔案系統）。"""
    try:
        if not WINDOWS:
            mounts = [line.split()[1:3] for line in Path("/proc/mounts").read_text().splitlines()]
            point, system = max((entry for entry in mounts if folder.is_relative_to(entry[0])), key=lambda entry: len(entry[0]))
            return ("網路磁碟" if system.startswith(("nfs", "cifs", "fuse", "smb")) else "本機磁碟"), system
        root = ctypes.create_unicode_buffer(512)
        if not _kernel32.GetVolumePathNameW(str(folder), root, 512):
            return None, None
        system_name = ctypes.create_unicode_buffer(64)
        known = _kernel32.GetVolumeInformationW(root.value, None, 0, None, None, None, system_name, 64)
        return _DRIVES.get(_kernel32.GetDriveTypeW(root.value)), system_name.value if known else None
    except (OSError, ValueError, IndexError):
        return None, None


def windows_release() -> Optional[str]:
    if not WINDOWS:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
            shown = winreg.QueryValueEx(key, "DisplayVersion")[0]
            edition = winreg.QueryValueEx(key, "EditionID")[0]
        return f"Windows {platform.release()} {edition} {shown}（組建 {platform.version()}）"
    except OSError:
        return f"Windows {platform.release()}（組建 {platform.version()}）"


def clock_source() -> Optional[bool]:
    """Windows 時間服務目前有沒有和時間來源同步；查不到時是 None。

    w32tm 的文字會隨系統語言改變，但第一行固定是閏秒指示（3 代表沒有同步），第二行固定是層級（0 代表不明）。
    """
    if not WINDOWS:
        return None
    tool = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "w32tm.exe"
    try:
        done = subprocess.run([str(tool), "/query", "/status"], capture_output=True, timeout=20, creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        return None
    numbers = [re.search(rb":\s*(\d+)", line) for line in done.stdout.splitlines()[:2]]
    if done.returncode or len(numbers) < 2 or not all(numbers):
        return None
    leap, stratum = (int(found[1]) for found in numbers)  # type: ignore[index]
    return leap != 3 and 0 < stratum < 16


def member_of_administrators() -> Optional[bool]:
    """目前帳號是不是 Administrators 的成員（包含沒有提升權限的情況）。"""
    if not WINDOWS:
        return os.geteuid() == 0
    tool = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "whoami.exe"
    try:
        done = subprocess.run([str(tool), "/groups", "/fo", "csv", "/nh"], capture_output=True, timeout=20, creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        return None
    return b"S-1-5-32-544" in done.stdout if not done.returncode else None


def disk_latency(folder: Path, rounds: int = 1, size: int = 4096) -> Tuple[List[float], List[float]]:
    """（寫入並等待磁碟完成, 讀取）各花幾毫秒。讀取剛寫入的內容，多半來自系統快取。"""
    writes, reads = [], []
    descriptor, name = tempfile.mkstemp(prefix=".latency-", dir=folder)
    try:
        content = os.urandom(size)
        for _ in range(rounds):
            start = time.perf_counter()
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, content)
            os.fsync(descriptor)
            middle = time.perf_counter()
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.read(descriptor, size)
            writes.append((middle - start) * 1000)
            reads.append((time.perf_counter() - middle) * 1000)
    finally:
        os.close(descriptor)
        os.unlink(name)
    return writes, reads


class Resources:
    """負載執行期間定期記錄資源。folder 是測試工作資料夾，磁碟延遲在那裡量。"""

    def __init__(self, folder: Path, interval: float) -> None:
        self.folder, self.interval = folder, interval
        self.samples: List[Dict[str, Any]] = []
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _sample(self) -> None:
        row: Dict[str, Any] = {"秒": round(time.monotonic() - self._started, 1), "服務（含量測程式）MB": process_memory(), **memory(), **page_file()}
        try:
            writes, reads = disk_latency(self.folder)
            row |= {"磁碟寫入毫秒": round(writes[0], 2), "磁碟讀取毫秒": round(reads[0], 2)}
            row["磁碟可用 GB"] = round(shutil.disk_usage(self.folder).free / 1024 ** 3, 2)
        except OSError:
            row["磁碟寫入毫秒"] = None
        self.samples.append(row)

    def _run(self) -> None:
        while not self._done.wait(self.interval):
            self._sample()

    def __enter__(self) -> "Resources":
        self._started, self._cpu = time.monotonic(), time.process_time()
        self._sample()
        self._thread.start()
        return self

    def __exit__(self, *_details: Any) -> None:
        self._done.set()
        self._thread.join()
        self._sample()
        elapsed = time.monotonic() - self._started
        self.cpu_percent = round(100 * (time.process_time() - self._cpu) / max(elapsed, 0.001) / (os.cpu_count() or 1), 1)


if __name__ == "__main__":
    sys.exit("這個檔案由其他驗收工具使用")
