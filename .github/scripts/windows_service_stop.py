"""Windows 正式服務的正常停止驗證（RISK-19 方案 C）。只在 CI 的一次性 Windows 主機執行。

照 deploy/README.md：NSSM 執行 deploy/start-service.ps1，停止時由 NSSM 送出 Ctrl+C。這裡不自己送 Ctrl+C，
也不直接結束 Python，只要求 Windows 停止服務，再看實際的 Python 程序怎麼結束。

只看外層服務「已停止」不夠：NSSM 會在逾時之後強制結束程序，服務的狀態仍是已停止，結束代碼也可能是 0。
所以每次停止都記下 NSSM、PowerShell 與 Python 各自的結束時間與代碼，再用服務自己的紀錄判斷是不是走完停止流程。

用法：python windows_service_stop.py <nssm.exe> <空的工作資料夾>（系統管理員）
"""

import base64
import csv
import ctypes
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PYTHON = ROOT / "python" / "python.exe"
SERVICE = "photobooth-stop-ci"
PORT = 8781
STOP_LIMIT = 90.0       # 這麼久還沒有停止就算逾時
READY_LIMIT = 120.0
IDLE_CYCLES = 5
BUSY_PHOTOS = 8
KNOWN_LIMIT = "慢速下載中"  # 啟動指令沒有設定等待連線結束的上限：只記錄現況，不算通過，也不讓檢查失敗

NORMAL, TIMED_OUT, FORCED, CRASHED = "正常停止", "逾時", "強制結束", "異常結束"
FINISHED = ("Application shutdown complete.", "Finished server process")  # uvicorn 走完停止流程才會寫
CRASH_CODES = range(0xC0000000, 0xD0000000)
CTRL_C_EXIT = 0xC000013A  # 主控台被關閉或 Ctrl+C 沒有處理：被外面結束，不是崩潰


def classify(exited: bool, code: "int | None", log: str) -> str:
    """只看 Python 程序：有沒有在時限內結束、代碼，以及服務自己的停止紀錄。"""
    if not exited:
        return TIMED_OUT
    if code in CRASH_CODES and code != CTRL_C_EXIT:
        return CRASHED
    if code == CTRL_C_EXIT or not all(text in log for text in FINISHED):
        return FORCED  # 代碼是 0 也一樣：被強制結束的程序，代碼由結束它的程式決定
    return NORMAL if code == 0 else CRASHED


# ── HTTP 與 WebSocket（只用標準函式庫）──

class Client:
    def __init__(self, port: int) -> None:
        self.port, self.cookies = port, {}

    def request(self, path: str, body: "dict | None" = None) -> dict:
        headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        if body is not None:
            headers |= {"Content-Type": "application/json", "X-CSRF-Token": self.request("/api/auth/csrf")["token"]}
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", None if body is None else json.dumps(body).encode(), headers)
        with urllib.request.urlopen(request, timeout=10) as response:
            for line in response.headers.get_all("Set-Cookie") or []:
                self.cookies |= {name: item.value for name, item in SimpleCookie(line).items()}
            return json.loads(response.read())

    def websocket(self) -> socket.socket:
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        host = f"127.0.0.1:{self.port}"
        connection.sendall((
            f"GET /ws/photos HTTP/1.1\r\nHost: {host}\r\nOrigin: http://{host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\nSec-WebSocket-Version: 13\r\n"
            f"Cookie: {'; '.join(f'{k}={v}' for k, v in self.cookies.items())}\r\n\r\n").encode())
        answer = connection.recv(4096)
        if b" 101 " not in answer.split(b"\r\n")[0]:
            raise RuntimeError(f"WebSocket 沒有連上：{answer.splitlines()[0]!r}")
        return connection


def close_code(connection: socket.socket) -> str:
    """服務停止後 WebSocket 收到的關閉代碼；沒有收到就說明連線怎麼斷的。"""
    connection.settimeout(5)
    data = b""
    try:
        while chunk := connection.recv(4096):
            data += chunk
    except OSError as exc:
        if b"\x88" not in data:
            return f"沒有關閉訊息（{type(exc).__name__}）"
    at = data.rfind(b"\x88")
    return str(int.from_bytes(data[at + 2:at + 4], "big")) if at >= 0 and len(data) >= at + 4 else "沒有關閉訊息"


# ── Windows ──

def run(*command: object, check: bool = True) -> str:
    done = subprocess.run([str(part) for part in command], capture_output=True, timeout=120)
    text = (done.stdout + done.stderr).replace(b"\0", b"").decode("utf-8", "replace").strip()
    if check and done.returncode:
        raise RuntimeError(f"{Path(str(command[0])).name} 失敗（{done.returncode}）：{text[-600:]}")
    return text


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


def service_state() -> str:
    return re.search(r"STATE\s+: \d+\s+(\w+)", run("sc.exe", "query", SERVICE))[1]


def locked_files(*folders: Path) -> list:
    """用不共用的方式開啟每個檔案：還被任何程序開著就會失敗。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    left = []
    for path in (p for folder in folders for p in folder.rglob("*") if p.is_file()):
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            left.append(f"{path.name}（{ctypes.get_last_error()}）")
        else:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    return left


class Host:
    def __init__(self, nssm: str, work: Path) -> None:
        self.nssm, self.work = nssm, work
        self.storage, self.logs, self.secrets = work / "data" / "storage", work / "data" / "logs", work / "data" / "secrets"
        self.output = work / "service.log"
        self.environment = {
            "PORT": PORT, "PB_TEST_STORAGE_DIR": self.storage, "LOG_DIR": self.logs, "MFA_SECRETS_DIR": self.secrets,
            "BACKUP_WORK_DIR": work / "data" / "backup_work",
        }
        self.password = secrets.token_urlsafe(18)  # 每次不同，不寫進程式、紀錄或報告
        self.rows: list = []
        self.port, self.client = PORT, Client(PORT)
        self.profile = ""

    def install(self) -> None:
        run(self.nssm, "install", SERVICE, "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", ROOT / "deploy" / "start-service.ps1")
        for name, *value in (("AppDirectory", ROOT), ("AppStdout", self.output), ("AppStderr", self.output), ("Start", "SERVICE_DEMAND_START"),
                             ("AppEnvironmentExtra", *(f"{k}={v}" for k, v in self.environment.items()))):
            run(self.nssm, "set", SERVICE, name, *value)

    def log(self) -> str:
        return self.output.read_bytes().decode("utf-8", "replace") if self.output.exists() else ""

    def app_log(self) -> str:
        return "".join(path.read_text(encoding="utf-8", errors="replace") for path in sorted(self.logs.glob("*.log")))

    def start(self) -> float:
        began = time.monotonic()
        run("sc.exe", "start", SERVICE)
        while time.monotonic() - began < READY_LIMIT:
            try:
                self.client.request("/health/ready")
                break
            except (OSError, ValueError):
                time.sleep(0.5)
        else:
            raise RuntimeError("服務沒有在時限內可以使用：" + self.log()[-1500:])
        return time.monotonic() - began

    def tree(self) -> list:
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
        return chain

    def storage_lock_free(self) -> str:
        code = ("import sys\nfrom app import config, storage_lock\n"
                "try:\n    with storage_lock.hold(config.STORAGE_DIR, storage_lock.BACKUP): pass\n"
                "except storage_lock.StorageLockError:\n    sys.exit(3)\n")
        done = subprocess.run([str(PYTHON), "-X", "utf8", "-c", code], cwd=ROOT / "backend", capture_output=True, timeout=60,
                              env={**os.environ, **{k: str(v) for k, v in self.environment.items()}})
        return {0: "已釋放", 3: "仍被占用"}.get(done.returncode, f"無法確認（{done.returncode}）")

    def stop(self, scenario: str, started: float, during=lambda: "", request=None, chain=None) -> dict:
        chain = chain or self.tree()
        python, shell, nssm = chain[0], chain[1], chain[-1]
        pending = self.pending_thumbs()
        before, app_before, wall, began = len(self.log()), len(self.app_log()), time.time(), time.monotonic()
        (request or (lambda: run("sc.exe", "stop", SERVICE)))()
        while time.monotonic() - began < STOP_LIMIT and not (python.exited() and nssm.exited()):
            time.sleep(0.05)
        in_time = python.exited()
        time.sleep(1)
        note = during()
        log = self.log()[before:]
        after = lambda process: None if process.ended_at() is None else round(process.ended_at() - wall, 2)  # noqa: E731
        left = [f"{row['Name']} {pid}" for pid, row in processes().items() if row["ExecutablePath"] == str(PYTHON)]
        events = powershell(
            f"Get-WinEvent -ErrorAction SilentlyContinue -FilterHashtable @{{LogName='Application'; ProviderName='nssm'; "
            f"StartTime=[DateTimeOffset]::FromUnixTimeMilliseconds({int(wall * 1000)}).LocalDateTime}} | "
            "Sort-Object TimeCreated | ForEach-Object { ($_.Message -replace '\\s+', ' ') }; exit 0")  # 沒有事件時也是正常
        row = {
            "profile": self.profile, "scenario": scenario, "result": classify(in_time, python.code(), log), "start_seconds": round(started, 1),
            "pending_thumbs": pending,
            "python_seconds": after(python), "python_code": _hex(python.code()), "powershell_seconds": after(shell),
            "powershell_code": _hex(shell.code()), "service_seconds": after(nssm), "service_code": _hex(nssm.code()), "service_state": service_state(),
            "lifespan_finished": FINISHED[0] in log, "server_finished": FINISHED[1] in log, "watcher_closed": "資料夾監聽服務已安全關閉" in self.app_log()[app_before:],
            "left_processes": left, "storage_lock": self.storage_lock_free(), "locked_files": locked_files(self.work / "data"),
            "temporary_files": [p.name for p in (self.work / "data").rglob("*.tmp")], "note": note,
        }
        self.rows.append(row)
        print(f"::group::[{self.profile}] {scenario}：{row['result']}", flush=True)
        print(json.dumps(row, ensure_ascii=False, indent=1))
        print("--- 服務輸出\n" + _safe(log[-2500:]))
        print("--- NSSM 事件\n" + events)
        print("::endgroup::", flush=True)
        for pid in (int(item.split()[-1]) for item in left):  # 已經記錄過，下一個情境要從乾淨的狀態開始
            run("taskkill", "/T", "/F", "/PID", pid, check=False)
        return row

    # ── 測試資料 ──

    def add_account(self) -> None:
        """以服務的帳號（SYSTEM）建立子帳號：受保護資料夾只接受服務帳號建立的檔案。"""
        script, secret, result = self.work / "account.py", self.work / "account.txt", self.work / "account.result"
        secret.write_text(self.password, encoding="ascii")
        lines = [f"os.environ[{key!r}] = {str(value)!r}" for key, value in self.environment.items()]
        script.write_text("\n".join([
            "import os, sys, pathlib", *lines, f"sys.path.insert(0, {str(ROOT / 'backend')!r})", "from app import auth, config",
            "auth.use_file(config.ACCOUNTS_FILE)", f"password = pathlib.Path({str(secret)!r}).read_text()",
            f"pathlib.Path({str(result)!r}).write_text(str(auth.add_account('ci-staff', password)[0]))"]), encoding="utf-8")
        powershell(
            f"Register-ScheduledTask -TaskName {SERVICE} -User SYSTEM -RunLevel Highest -Action "
            f"(New-ScheduledTaskAction -Execute '{PYTHON}' -Argument '-X utf8 \"{script}\"' -WorkingDirectory '{ROOT / 'backend'}') | Out-Null; "
            f"Start-ScheduledTask -TaskName {SERVICE}")
        for _ in range(60):
            if result.exists() and result.read_text():
                break
            time.sleep(1)
        powershell(f"Unregister-ScheduledTask -TaskName {SERVICE} -Confirm:$false")
        secret.unlink()
        if not result.exists() or result.read_text() != "True":
            raise RuntimeError("測試帳號沒有建立成功")

    def sign_in(self) -> None:
        self.client.cookies.clear()
        self.client.request("/api/auth/login", {"username": "ci-staff", "password": self.password})

    def make_photo(self) -> Path:
        path = self.work / "synthetic.jpg"
        code = ("import os, sys\nfrom PIL import Image\n"
                "Image.frombytes('RGB', (1500, 1000), os.urandom(4500000)).resize((6000, 4000)).save(sys.argv[1], quality=92)")
        run(PYTHON, "-c", code, path)
        return path

    def camera(self, photo: Path, count: int, name: str) -> None:
        for number in range(count):
            temporary = self.storage / "incoming" / f"{name}{number}.part"
            shutil.copyfile(photo, temporary)
            temporary.rename(temporary.with_suffix(".jpg"))

    def wait_for(self, text: str, count: int, since: int, limit: float = 90) -> None:
        began = time.monotonic()
        while self.app_log()[since:].count(text) < count:
            if time.monotonic() - began > limit:
                raise RuntimeError(f"等不到服務紀錄：{text}")
            time.sleep(0.05)

    def photos(self) -> dict:
        """照片、縮圖與取件授權的數量；不輸出取件碼。"""
        code = ("import json\nfrom app import config\nd = json.loads(config.PICKUP_ACCESS_FILE.read_bytes())\n"
                "states = {}\nfor g in d.get('grants', {}).values(): states[g['state']] = states.get(g['state'], 0) + 1\n"
                "print(json.dumps(states))")
        done = subprocess.run([str(PYTHON), "-X", "utf8", "-c", code], cwd=ROOT / "backend", capture_output=True, text=True, encoding="utf-8",
                              env={**os.environ, **{k: str(v) for k, v in self.environment.items()}}, timeout=60)
        incoming = self.storage / "incoming"
        return {"photos": len(list(incoming.glob("*.jpg"))), "thumbs": len(list((self.storage / "thumbs").glob("*.webp"))),
                "grants": json.loads(done.stdout) if done.returncode == 0 else f"讀不到（{done.returncode}）"}

    def pending_thumbs(self) -> int:
        """已經收到、還沒有產生縮圖的照片。"""
        return len(list((self.storage / "incoming").glob("*.jpg"))) - len(list((self.storage / "thumbs").glob("*.webp")))

    def slow_download(self) -> socket.socket:
        """開始下載一張原圖，收到開頭之後就不再讀取，像網路很慢的手機。"""
        name = next((self.storage / "incoming").glob("*.jpg")).name
        connection = socket.socket()
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        connection.connect(("127.0.0.1", self.port))
        cookie = "; ".join(f"{k}={v}" for k, v in self.client.cookies.items())
        connection.sendall(f"GET /static/incoming/{name} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nCookie: {cookie}\r\n\r\n".encode())
        answer = connection.recv(64)
        if b" 200 " not in answer:
            raise RuntimeError(f"下載沒有開始：{answer[:20]!r}")
        return connection

    def scenarios(self, profile: str, photo: Path) -> None:
        self.profile = profile
        for number in range(IDLE_CYCLES):
            started = self.start()
            time.sleep(2)
            self.stop(f"閒置 {number + 1}/{IDLE_CYCLES}", started)
        tag = "a" if profile == "預設" else "b"

        started, since = self.start(), len(self.app_log())
        self.camera(photo, 2, f"done{tag}")
        self.wait_for("取件碼已指派", 2, since)
        time.sleep(8)  # 縮圖也完成
        self.stop("收件完成後", started, lambda: json.dumps(self.photos(), ensure_ascii=False))

        started, since, chain = self.start(), len(self.app_log()), self.tree()  # 先找好程序，照片進來後才能馬上停止
        self.camera(photo, BUSY_PHOTOS, f"busy{tag}")
        self.wait_for("取件碼已指派", 1, since)
        row = self.stop("照片與縮圖處理中", started, lambda: json.dumps(self.photos(), ensure_ascii=False), chain=chain)
        if row["pending_thumbs"] < 1:
            raise RuntimeError("要求停止時縮圖已經全部完成，沒有測到處理中的情境")

        started = self.start()
        self.sign_in()
        time.sleep(8)  # 上一個情境沒有處理完的照片
        found = self.photos()
        if found["grants"] != {"active": found["photos"]}:
            raise RuntimeError(f"處理中停止再啟動之後，照片與取件授權的數量不同：{found}")
        again = json.dumps(found, ensure_ascii=False)
        connection = self.client.websocket()
        time.sleep(1)
        self.stop("WebSocket 連線中", started, lambda: f"重新啟動後 {again}；WebSocket 關閉代碼 {close_code(connection)}")

        started = self.start()
        self.sign_in()  # 重新啟動後能登入，代表資料沒有損壞
        self.stop("停止後重新啟動", started, lambda: json.dumps(self.photos(), ensure_ascii=False))

        started = self.start()
        self.sign_in()
        with self.slow_download():
            self.stop(KNOWN_LIMIT, started)

    def control(self) -> None:
        """對照組：真的強制結束，證明上面的判斷分得出來。"""
        self.profile = "對照組"
        started = self.start()
        pid = self.tree()[-1].pid
        self.stop("直接結束所有程序", started, request=lambda: run("taskkill", "/T", "/F", "/PID", pid))


def _hex(code: "int | None") -> "str | None":
    return None if code is None else str(code) if code < 0x10000 else f"0x{code:08X}"


def _safe(text: str) -> str:
    return re.sub(r"(?i)(password|token|code|密碼|取件碼)(\S*[=:：]\s*)\S+", r"\1\2***", text)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    nssm, work = sys.argv[1], Path(sys.argv[2])
    work.mkdir(parents=True)
    host = Host(nssm, work)
    host.install()
    try:
        host.start()
        host.add_account()
        host.profile = "準備"
        host.stop("建立帳號後", 0)
        photo = host.make_photo()
        host.scenarios("預設", photo)
        run(nssm, "set", SERVICE, "AppStopMethodConsole", 60000)
        host.scenarios("等待 60 秒", photo)
        host.control()
    finally:
        run("sc.exe", "stop", SERVICE, check=False)
        time.sleep(5)
        run(nssm, "remove", SERVICE, "confirm", check=False)
    out = io.StringIO()
    writer = csv.DictWriter(out, host.rows[0], delimiter="\t", lineterminator="\n")
    writer.writeheader()
    writer.writerows(host.rows)
    print("===== 結果 =====\n" + out.getvalue())
    if host.rows[-1]["result"] != FORCED:
        print("對照組沒有被認出是強制結束，這次的判斷不可信")
        return 2
    for row in host.rows[:-1]:
        if row["scenario"] == KNOWN_LIMIT:
            print(f"::warning::已知限制 [{row['profile']}] {KNOWN_LIMIT}：{row['result']}，{row['python_seconds']} 秒")
    counted = [row for row in host.rows[:-1] if row["scenario"] != KNOWN_LIMIT]
    wrong = [row for row in counted if row["result"] != NORMAL or row["left_processes"] or row["storage_lock"] != "已釋放" or row["locked_files"]]
    for row in wrong:
        print(f"::error::[{row['profile']}] {row['scenario']}：{row['result']}")
    print(f"正常停止 {len(counted) - len(wrong)}/{len(counted)}（不含對照組與已知限制）")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
