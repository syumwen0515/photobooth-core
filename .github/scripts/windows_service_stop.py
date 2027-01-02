"""Windows 正式服務的正常停止驗證。只在 CI 的一次性 Windows 主機執行；情境與判定在 service_stop.py。

照 deploy/README.md：NSSM 執行 deploy/start-service.ps1，並設定文件裡的停止等待時間。停止時只要求 Windows 停止服務，由 NSSM 送出 Ctrl+C。
NSSM 逾時之後會強制結束程序，服務的狀態仍是已停止，代碼也可能是 0，所以另外拿住 PowerShell 與 Python 的控制代碼。

用法：python windows_service_stop.py <nssm.exe> <空的工作資料夾>（系統管理員）
"""

import ctypes
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from service_stop import BACKEND, ROOT, Host, run  # noqa: E402

SERVICE = "photobooth-stop-ci"
PORT = 8781


def powershell(script: str) -> str:
    return run("powershell", "-NoProfile", "-NonInteractive", "-Command", script)


def processes() -> dict:
    rows = json.loads(powershell(
        "ConvertTo-Json -Compress @(Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, Name, ExecutablePath)"))
    return {row["ProcessId"]: row for row in rows}


class Process:
    """先拿住程序的控制代碼：結束之後仍讀得到結束時間與代碼，編號被重複使用也不會認錯。"""

    def __init__(self, pid: int, name: str) -> None:
        self.pid, self.name = pid, name
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.restype = ctypes.c_void_p
        self.handle = self.kernel.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE、QUERY_LIMITED_INFORMATION
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def exited(self) -> bool:
        return self.kernel.WaitForSingleObject(ctypes.c_void_p(self.handle), 0) == 0

    def code(self) -> "int | None":
        value = ctypes.c_ulong()
        self.kernel.GetExitCodeProcess(ctypes.c_void_p(self.handle), ctypes.byref(value))
        return value.value if self.exited() else None

    def ended_at(self) -> "float | None":
        times = [ctypes.c_ulonglong() for _ in range(4)]
        self.kernel.GetProcessTimes(ctypes.c_void_p(self.handle), *map(ctypes.byref, times))
        return times[1].value / 1e7 - 11644473600 if self.exited() else None


def locked_files(folder: Path) -> list:
    """用不共用的方式開啟每個檔案：還被任何程序開著就會失敗。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    left = []
    for path in (p for p in folder.rglob("*") if p.is_file()):
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            left.append(f"{path.name}（{ctypes.get_last_error()}）")
        else:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    return left


class WindowsHost(Host):
    python = ROOT / "python" / "python.exe"

    def __init__(self, nssm: str, work: Path) -> None:
        data = work / "data"
        super().__init__(work, PORT, data)
        self.nssm, self.output = nssm, work / "service.log"
        self.environment = {"PORT": PORT, "PB_TEST_STORAGE_DIR": self.storage, "LOG_DIR": self.logs, "MFA_SECRETS_DIR": data / "secrets",
                            "BACKUP_WORK_DIR": data / "backup_work"}

    def install(self) -> None:
        run(self.nssm, "install", SERVICE, "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", ROOT / "deploy" / "start-service.ps1")
        for name, *value in (("AppDirectory", ROOT), ("AppStdout", self.output), ("AppStderr", self.output), ("Start", "SERVICE_DEMAND_START"),
                             ("AppEnvironmentExtra", *(f"{k}={v}" for k, v in self.environment.items()))):
            run(self.nssm, "set", SERVICE, name, *value)
        # 套用文件裡的停止設定，再讀回來確認
        name, value = re.search(r"nssm set \S+ (AppStopMethodConsole) (\d+)", (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")).groups()
        run(self.nssm, "set", SERVICE, name, value)
        if (applied := run(self.nssm, "get", SERVICE, name)) != value:
            raise RuntimeError(f"NSSM 的 {name} 是 {applied}，不是 {value}")
        print(f"NSSM {name} = {applied}", flush=True)

    def start_service(self) -> None:
        run("sc.exe", "start", SERVICE)

    def request_stop(self) -> None:
        run("sc.exe", "stop", SERVICE)

    def force_stop(self) -> None:
        run("taskkill", "/T", "/F", "/PID", self.chain[-1].pid)

    def log(self) -> str:
        return self.output.read_bytes().decode("utf-8", "replace") if self.output.exists() else ""

    def processes(self) -> list:
        """NSSM → PowerShell → Python。從實際在聽這個埠的程序往上找，不是只看服務登記的那一個。"""
        found = processes()
        pid = int(powershell(f"(Get-NetTCPConnection -LocalPort {PORT} -State Listen | Select-Object -First 1).OwningProcess"))
        chain = []
        while pid in found and found[pid]["Name"].lower() != "services.exe":
            chain.append(Process(pid, found[pid]["Name"]))
            pid = found[pid]["ParentProcessId"]
        names = [process.name.lower() for process in chain]
        if names[:2] != ["python.exe", "powershell.exe"] or not names[-1].startswith("nssm"):
            raise RuntimeError(f"程序關係和正式服務不同：{names}")
        self.chain = chain
        return chain

    def after_stop(self) -> "tuple[dict, list]":
        query = run("sc.exe", "query", SERVICE)
        state = re.search(r"STATE\s+: \d+\s+(\w+)", query)[1]
        code = int(re.search(r"WIN32_EXIT_CODE\s+: (\d+)", query)[1])
        left = [pid for pid, row in processes().items() if row["ExecutablePath"] == str(self.python)]
        locked, lock = locked_files(self.data), self._storage_lock()
        wrong = [f"服務狀態 {state}"] if state != "STOPPED" else []
        wrong += [f"服務代碼 {code}"] if code else []
        wrong += [f"殘留程序 {len(left)} 個"] if left else []
        wrong += [f"storage 使用權{lock}"] if lock != "已釋放" else []
        wrong += [f"被占用的檔案：{name}" for name in locked]
        for pid in left:  # 已經記錄，下一個情境要從乾淨的狀態開始
            run("taskkill", "/T", "/F", "/PID", pid, check=False)
        return {"service": f"{state} {code}", "left_processes": len(left), "storage_lock": lock, "locked_files": locked}, wrong

    def _storage_lock(self) -> str:
        code = ("import sys\nfrom app import config, storage_lock\n"
                "try:\n    with storage_lock.hold(config.STORAGE_DIR, storage_lock.BACKUP): pass\n"
                "except storage_lock.StorageLockError:\n    sys.exit(3)\n")
        done = subprocess.run([str(self.python), "-X", "utf8", "-c", code], cwd=BACKEND, capture_output=True, timeout=60,
                              env={**os.environ, **{k: str(v) for k, v in self.environment.items()}})
        return {0: "已釋放", 3: "仍被占用"}.get(done.returncode, f"無法確認（{done.returncode}）")

    def as_service(self, script: str) -> str:
        """以服務的帳號（SYSTEM）執行：受保護資料夾只接受服務帳號建立的檔案。"""
        program, result = self.work / "task.py", self.work / "task.result"
        result.unlink(missing_ok=True)
        lines = [f"os.environ[{key!r}] = {str(value)!r}" for key, value in self.environment.items()]
        body = "{'__name__': 'task'}"
        program.write_text("\n".join([
            "import io, os, pathlib, sys, traceback", *lines, f"sys.path.insert(0, {str(BACKEND)!r})", "sys.stdout, good = io.StringIO(), True",
            f"try:\n    exec({script!r}, {body})\nexcept BaseException:\n    good = False\n    traceback.print_exc(file=sys.stdout)",
            f"partial = pathlib.Path({str(result)!r} + '.new')", "partial.write_text(('+' if good else '-') + sys.stdout.getvalue(), encoding='utf-8')",
            f"partial.rename({str(result)!r})"]), encoding="utf-8")
        powershell(
            f"Register-ScheduledTask -Force -TaskName {SERVICE} -User SYSTEM -RunLevel Highest -Action "
            f"(New-ScheduledTaskAction -Execute '{self.python}' -Argument '-X utf8 \"{program}\"' -WorkingDirectory '{BACKEND}') | Out-Null; "
            f"Start-ScheduledTask -TaskName {SERVICE}")
        for _ in range(240):
            if result.exists():
                break
            time.sleep(0.5)
        powershell(f"Unregister-ScheduledTask -TaskName {SERVICE} -Confirm:$false")
        program.unlink()
        text = result.read_text(encoding="utf-8") if result.exists() else "-沒有執行"
        result.unlink(missing_ok=True)
        if text[0] != "+":
            raise RuntimeError("以服務帳號執行失敗：" + text[-1500:])
        return text[1:]

    def remove(self) -> None:
        run("sc.exe", "stop", SERVICE, check=False)
        time.sleep(5)
        run(self.nssm, "remove", SERVICE, "confirm", check=False)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    work = Path(sys.argv[2])
    work.mkdir(parents=True)
    host = WindowsHost(sys.argv[1], work)
    host.install()
    try:
        host.prepare()
        return host.scenarios()
    finally:
        host.remove()


if __name__ == "__main__":
    sys.exit(main())
