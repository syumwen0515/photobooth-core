"""正式服務的正常停止驗證（RISK-19 方案 C、RISK-37）：Windows 與 Linux 共用的情境、資料核對與判定。

只在 CI 的一次性主機執行，使用合成照片與每次隨機的測試帳號；不輸出取件碼、密碼或金鑰。
平台的部分在 windows_service_stop.py 與 linux_service_stop.py，各自使用 deploy/ 裡的正式範本。

外層服務顯示「已停止」不代表正常停止，所以每一次都要同時符合 Host.stop() 列出的全部條件，少一項就是失敗。
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import time
import urllib.error
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
STOP_BUDGET = 30.0      # deploy/README.md：監督器等待的時間；正常停止必須在這之內
STOP_LIMIT = 90.0       # 這麼久還沒有停止就算逾時
READY_LIMIT = 120.0
IDLE_CYCLES = 5
BUSY_PHOTOS = 8

NORMAL, TIMED_OUT, FORCED, CRASHED = "正常停止", "逾時", "強制結束", "異常結束"
CONNECTIONS, LIFESPAN, SERVER = "Waiting for application shutdown.", "Application shutdown complete.", "Finished server process"
WATCHER, ASSIGNED = "資料夾監聽服務已安全關閉", "取件碼已指派: "
CRASH_CODES = range(0xC0000000, 0xD0000000)
CRASH_SIGNALS = (-4, -6, -7, -8, -11)  # Linux：程序自己崩潰的訊號；-9（SIGKILL）是被外面結束
CTRL_C_EXIT = 0xC000013A  # 主控台被關閉或 Ctrl+C 沒有處理：被外面結束，不是崩潰


def classify(exited: bool, code: "int | None", log: str, normal: int = 0) -> str:
    """只看 Python 程序：有沒有在時限內結束、代碼，以及服務自己的停止紀錄。normal：這個平台正常停止的代碼。"""
    if not exited:
        return TIMED_OUT
    if code in CRASH_CODES and code != CTRL_C_EXIT or code in CRASH_SIGNALS:
        return CRASHED
    if code == CTRL_C_EXIT or LIFESPAN not in log or SERVER not in log:
        return FORCED  # 代碼是 0 也一樣：被強制結束的程序，代碼由結束它的程式決定
    return NORMAL if code == normal else CRASHED


# ── HTTP 與 WebSocket（只用標準函式庫）──

class Client:
    def __init__(self, port: int) -> None:
        self.port, self.cookies, self.last_step = port, {}, 0

    def _headers(self) -> dict:
        return {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}

    def request(self, path: str, body: "dict | None" = None) -> dict:
        headers = {} if body is None else {"Content-Type": "application/json", "X-CSRF-Token": self.request("/api/auth/csrf")["token"]}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", None if body is None else json.dumps(body).encode(), headers | self._headers())
        with urllib.request.urlopen(request, timeout=10) as response:
            for line in response.headers.get_all("Set-Cookie") or []:
                self.cookies |= {name: item.value for name, item in SimpleCookie(line).items()}
            return json.loads(response.read())

    def photo(self, code: str) -> "str | int":
        """以取件碼下載：成功時是內容的雜湊，否則是狀態碼。"""
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/photo/{code}?prefetch=1", timeout=60) as response:
                return hashlib.sha256(response.read()).hexdigest()
        except urllib.error.HTTPError as error:
            return error.code

    def sign_in(self, password: str, secret: str) -> None:
        self.cookies.clear()
        if self.request("/api/auth/login", {"username": "ci-staff", "password": password}).get("mfa") != "code":
            raise RuntimeError("測試帳號沒有要求兩步驟驗證")
        while (step := int(time.time()) // 30) <= self.last_step:  # 同一組驗證碼不能用第二次
            time.sleep(1)
        self.last_step = step
        self.request("/api/auth/mfa/verify", {"code": totp(secret, step)})
        if self.request("/api/auth/me")["username"] != "ci-staff":
            raise RuntimeError("兩步驟驗證之後沒有登入")

    def websocket(self) -> socket.socket:
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        host = f"127.0.0.1:{self.port}"
        connection.sendall((
            f"GET /ws/photos HTTP/1.1\r\nHost: {host}\r\nOrigin: http://{host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\nSec-WebSocket-Version: 13\r\n"
            f"Cookie: {self._headers()['Cookie']}\r\n\r\n").encode())
        answer = connection.recv(4096)
        if b" 101 " not in answer.split(b"\r\n")[0]:
            raise RuntimeError(f"WebSocket 沒有連上：{answer.splitlines()[0]!r}")
        return connection

    def slow_download(self, name: str) -> socket.socket:
        """開始下載一張原圖，收到開頭之後就不再讀取，像網路很慢的手機。"""
        connection = socket.socket()
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        connection.connect(("127.0.0.1", self.port))
        connection.sendall(f"GET /static/incoming/{name} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nCookie: {self._headers()['Cookie']}\r\n\r\n".encode())
        if b" 200 " not in connection.recv(64):
            raise RuntimeError("下載沒有開始")
        return connection


def totp(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret + "=" * (-len(secret) % 8)), struct.pack(">Q", step), hashlib.sha1).digest()
    return str((struct.unpack(">I", digest[digest[-1] & 15:][:4])[0] & 0x7FFFFFFF) % 10 ** 6).zfill(6)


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


def run(*command: object, check: bool = True, keep_errors: bool = True, **options) -> str:
    done = subprocess.run([str(part) for part in command], capture_output=True, timeout=300, **options)
    good, every = ((data.replace(b"\0", b"").decode("utf-8", "replace").strip()) for data in (done.stdout, done.stdout + done.stderr))
    if check and done.returncode:
        raise RuntimeError(f"{Path(str(command[0])).name} 失敗（{done.returncode}）：{safe(every[-600:])}")
    return every if keep_errors else good


# ── 資料核對 ──

# 由服務使用的 Python 執行：以產品自己的程式讀取並檢查授權檔與帳號檔，格式不完整就會失敗
SNAPSHOT = """
import hashlib, json, sys
from app import auth, config, photo_metadata, pickup_data
data = pickup_data.Data()
if config.PICKUP_ACCESS_FILE.exists():  # 第一張照片進來才會建立；之後不見了，已完成的授權就對不起來
    raw = config.PICKUP_ACCESS_FILE.read_bytes()
    parsed = json.loads(raw)
    assert pickup_data.intact(raw, parsed), "damaged access file"
    data = pickup_data.Data.decode(parsed)
accounts = auth.parse_accounts(config.ACCOUNTS_FILE.read_bytes())
digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
found = []
for key, grant in data.grants.items():
    photo = data.photos[grant["photo_id"]]
    path = config.INCOMING_DIR / photo["file"]
    served = None  # 產品會交給客人的內容；讀不出完整照片時是 None
    if grant["state"] == "active" and path.exists():
        try:
            served = hashlib.sha256(b"".join(photo_metadata.plan_clean_photo(path).iter_bytes())).hexdigest()
        except (OSError, ValueError):
            pass
    found.append(dict(grant=key, photo=grant["photo_id"], file=photo["file"], recorded=photo["sha256"], state=grant["state"],
                      reason=grant["reason"], code=grant["code"], served=served))
json.dump(dict(grants=found, files={p.name: digest(p) for p in config.INCOMING_DIR.iterdir() if p.is_file()},
               accounts=sorted((a["username"], bool(a.get("mfa"))) for a in accounts)), sys.stdout)
"""


def camera_name(name: str) -> str:
    """收件後的檔名是 13 位數時間加上相機檔名；不完整的照片會換副檔名。"""
    return re.sub(r"^\d{13}_", "", name).replace(".incomplete", ".jpg")


def data_problems(found: dict, known: dict, sent: dict, broken: set, completed: set) -> list:
    """found 是這次讀到的資料。known：之前已完成的授權（檔名 → 紀錄）；sent：相機送出的檔名 → 內容雜湊；broken：刻意不完整的照片；
    completed：要求停止之前，服務紀錄已經寫明發出取件碼的檔名。"""
    grants, files, wrong = found["grants"], found["files"], []
    active = {grant["file"]: grant for grant in grants if grant["state"] == "active"}
    for field in ("file", "photo", "code"):
        values = [grant[field] for grant in grants if grant[field]]
        if len(values) != len(set(values)):
            wrong.append(f"授權重複：{field}")
    names = [camera_name(name) for name in files]
    wrong += [f"照片遺失或重複：{name}" for name in sent if names.count(name) != 1]
    wrong += [f"不是相機送出的照片：{name}" for name in names if name not in sent]
    wrong += [f"照片內容改變：{name}" for name, digest in files.items() if sent.get(camera_name(name)) != digest]
    for name, grant in active.items():
        if camera_name(name) in broken and name not in known:  # 只在出現的那一次記為問題，之後的情境仍看得出自己的結果
            wrong.append(f"不完整的照片可以取件：{name}")
        if name not in files or grant["recorded"] not in (None, files[name]):
            wrong.append(f"授權和照片不符：{name}")
    wrong += [f"已完成的照片失去授權：{name}" for name in completed - active.keys()]
    for name, before in known.items():
        if any(active.get(name, {}).get(field) != before[field] for field in ("grant", "photo", "code")):
            wrong.append(f"已完成的授權改變：{name}")
    return wrong


# ── 情境 ──

class Host:
    """一個平台要提供的部分：安裝與啟動服務、要求停止、正在執行的程序、停止後的狀態。"""

    normal_code = 0
    python: Path

    def __init__(self, work: Path, port: int, data: Path) -> None:
        self.work, self.storage, self.logs = work, data / "storage", data / "logs"
        self.data, self.client = data, Client(port)
        self.password, self.secret = secrets.token_urlsafe(18), ""  # 每次不同，不寫進程式、紀錄或報告
        self.rows: list = []
        self.sent: dict = {}
        self.broken: set = set()
        self.known: dict = {}
        self.leftovers: set = set()
        self.photo = b""

    environment: dict

    def start_service(self) -> None: raise NotImplementedError
    def request_stop(self) -> None: raise NotImplementedError
    def force_stop(self) -> None: raise NotImplementedError
    def log(self) -> str: raise NotImplementedError

    def processes(self) -> list:
        """第一個是實際提供服務的 Python，之後是外層的程序。每個有 name、exited()、code()、ended_at()。"""
        raise NotImplementedError

    def after_stop(self) -> "tuple[dict, list]":
        """(要記錄的狀態, 不正常的項目)：外層服務、殘留程序、storage 使用權、被占用的檔案。"""
        raise NotImplementedError

    def as_service(self, script: str) -> str:
        """以服務帳號執行一段 Python，回傳它寫出的內容。"""
        raise NotImplementedError

    def app_log(self) -> str:
        rotated = sorted(self.logs.glob("photobooth.log.*"), key=lambda path: -int(path.suffix[1:]))
        return "".join(path.read_text(encoding="utf-8", errors="replace") for path in (*rotated, self.logs / "photobooth.log") if path.exists())

    def hand_over(self, path: Path) -> None:
        """把測試放進去的檔案交給服務帳號。"""

    def snapshot(self) -> dict:
        return json.loads(self.as_service(SNAPSHOT))

    def start(self) -> float:
        began = time.monotonic()
        self.start_service()
        while time.monotonic() - began < READY_LIMIT:
            try:
                self.client.request("/health/ready")
                return time.monotonic() - began
            except (OSError, ValueError):
                time.sleep(0.5)
        raise RuntimeError("服務沒有在時限內可以使用：" + safe(self.log()[-1500:]))

    def stop(self, scenario: str, started: float, chain: "list | None" = None, request=None, during=lambda: [], check_time: bool = True) -> dict:
        """要求停止，記下每一步的時間，再核對所有條件。during 在停止後立刻執行，回傳它發現的問題。"""
        chain = chain or self.processes()
        python = chain[0]
        pending = len(list((self.storage / "incoming").glob("*.jpg"))) - len(list((self.storage / "thumbs").glob("*.webp")))
        completed = {line.split(ASSIGNED)[1].strip() for line in self.app_log().splitlines() if ASSIGNED in line}
        before, app_before, wall, began = len(self.log()), len(self.app_log()), time.time(), time.monotonic()
        (request or self.request_stop)()
        seen: dict = {}
        while time.monotonic() - began < STOP_LIMIT:
            text, now = self.log()[before:], time.time() - wall
            for mark in (CONNECTIONS, LIFESPAN, SERVER):
                if mark in text:
                    seen.setdefault(mark, now)
            if all(process.exited() for process in chain):
                break
            time.sleep(0.05)
        wrong = during()
        time.sleep(1)
        log, in_time = self.log()[before:], python.exited()
        result = classify(in_time, python.code(), log, self.normal_code)
        outer, problems = self.after_stop()
        wrong += problems
        ended = {process.name: None if process.ended_at() is None else round(process.ended_at() - wall, 2) for process in chain}
        spent = ended[python.name]
        wrong += [f"{process.name} 沒有結束" for process in chain if not process.exited()]
        wrong += [f"{process.name} 代碼 {shown(process.code())}" for process in chain if process.exited() and process.code() != (self.normal_code if process is python else 0)]
        if check_time and (spent is None or spent > STOP_BUDGET):
            wrong.append(f"超過 {STOP_BUDGET:.0f} 秒")
        if WATCHER not in self.app_log()[app_before:]:
            wrong.append("資料夾監聽沒有正常關閉")
        left = {path.name for pattern in ("*.tmp", "*.part") for path in self.data.rglob(pattern)}
        wrong += [f"暫存檔：{name}" for name in sorted(left - self.leftovers)]  # 只在出現的那一次記為問題
        self.leftovers |= left
        facts = self.snapshot()
        wrong += data_problems(facts, self.known, self.sent, self.broken, completed)
        self.known = {grant["file"]: grant for grant in facts["grants"] if grant["state"] == "active"}
        marks = [seen.get(mark) for mark in (CONNECTIONS, LIFESPAN)]
        row = {
            "scenario": scenario, "result": result, "pass": result == NORMAL and not wrong, "problems": wrong, "start_seconds": round(started, 1),
            "connections_seconds": None if marks[0] is None else round(marks[0], 2),
            "saving_seconds": None if None in marks else round(marks[1] - marks[0], 2),
            "release_seconds": None if marks[1] is None or spent is None else round(spent - marks[1], 2),
            "ended_seconds": ended, "codes": {process.name: shown(process.code()) for process in chain}, **outer,
            "cut_requests": "timeout graceful shutdown exceeded" in log, "pending_thumbs": pending, "completed_before": len(completed),
            "photos": len(facts["files"]), "active": len(self.known), "held": sorted(camera_name(g["file"]) for g in facts["grants"] if g["state"] == "held"),
        }
        self.rows.append(row)
        print(f"::group::{scenario}：{result}，{'符合全部條件' if row['pass'] else '；'.join(wrong) or '不算通過'}", flush=True)
        print(json.dumps(row, ensure_ascii=False, indent=1) + "\n--- 服務輸出\n" + safe(log[-2500:]))
        print("::endgroup::", flush=True)
        return row

    # ── 測試資料 ──

    def prepare(self) -> None:
        self.start()
        self.secret = self.as_service(
            "import sys, time\nfrom app import auth, config, mfa_accounts, mfa_codes\nauth.use_file(config.ACCOUNTS_FILE)\n"
            f"assert auth.add_account('ci-staff', {self.password!r})[0]\nsecret = mfa_codes.new_totp_secret()\n"
            "mfa_accounts.enable(auth.identity_of(auth.find_account('ci-staff')), secret, mfa_codes.totp_at(secret, mfa_codes.time_step(time.time())))\n"
            "sys.stdout.write(mfa_codes.secret_text(secret).replace(' ', ''))")
        self.client.last_step = int(time.time()) // 30
        path = self.work / "synthetic.jpg"
        run(self.python, "-c", "import os, sys\nfrom PIL import Image\n"
            "Image.frombytes('RGB', (1500, 1000), os.urandom(4500000)).resize((6000, 4000)).save(sys.argv[1], quality=92)", path)
        self.photo = path.read_bytes()

    def camera(self, *names: str, broken: bool = False) -> None:
        """像相機一樣放進資料夾；每一張的內容都不同，才看得出有沒有對應錯誤。"""
        for name in names:
            content = self.photo[:-2] + b"\xff" * (len(self.sent) + 1) + self.photo[-2:]
            if broken:
                content = content[:len(content) // 3]
                self.broken.add(name)
            self.sent[name] = hashlib.sha256(content).hexdigest()
            temporary = self.storage / "incoming" / f"{name}.part"
            temporary.write_bytes(content)
            self.hand_over(temporary)
            temporary.rename(temporary.with_name(name))

    def wait_for(self, text: str, count: int, since: int, limit: float = 90) -> None:
        began = time.monotonic()
        while self.app_log()[since:].count(text) < count:
            if time.monotonic() - began > limit:
                raise RuntimeError(f"等不到服務紀錄：{text}")
            time.sleep(0.02)

    def after_restart(self, scenario: str) -> float:
        """重新啟動，確認資料都在、能以密碼與驗證碼登入，而且每個取件碼仍然拿到自己的照片。"""
        started = self.start()
        self.client.sign_in(self.password, self.secret)
        time.sleep(3)  # 啟動時已經補上沒有處理完的照片；等背景寫入完成再讀
        facts = self.snapshot()
        wrong = data_problems(facts, self.known, self.sent, self.broken, set())
        if ["ci-staff", True] not in facts["accounts"]:
            wrong.append("測試帳號或兩步驟驗證不見了")
        for grant in facts["grants"]:
            if not grant["code"]:
                continue
            answer = self.client.photo(grant["code"])
            if camera_name(grant["file"]) in self.broken and grant["state"] == "active":
                print(f"不完整的照片取件時的回應：{answer if isinstance(answer, int) else '有內容'}", flush=True)
            elif answer != (grant["served"] if grant["state"] == "active" else 404):
                wrong.append(f"取件結果不符：{grant['file']}")
        self.known = {grant["file"]: grant for grant in facts["grants"] if grant["state"] == "active"}
        row = {"scenario": f"{scenario}：重新啟動後的資料", "result": "相符" if not wrong else "不符", "pass": not wrong, "problems": wrong,
               "start_seconds": round(started, 1), "photos": len(facts["files"]), "active": len(self.known),
               "held": sorted(f"{camera_name(g['file'])}（{g['reason']}）" for g in facts["grants"] if g["state"] == "held")}
        self.rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        return started

    def scenarios(self) -> int:
        """回傳結束代碼：0 全部符合；1 有必要條件不符；2 對照組沒有被認出來，這次的判斷不可信。"""
        self.stop("建立帳號後", 0)
        for number in range(IDLE_CYCLES):
            started = self.start()
            time.sleep(2)
            self.stop(f"閒置 {number + 1}/{IDLE_CYCLES}", started)

        started, since = self.start(), len(self.app_log())
        self.camera("done0.jpg", "done1.jpg")
        self.wait_for(ASSIGNED, 2, since)
        time.sleep(8)  # 縮圖也完成
        self.stop("收件完成後", started)

        started, since, chain = self.after_restart("收件完成後"), len(self.app_log()), self.processes()  # 先找好程序，照片進來後才能馬上停止
        self.camera("broken0.jpg", broken=True)
        self.camera(*(f"busy{number}.jpg" for number in range(BUSY_PHOTOS)))
        self.wait_for(ASSIGNED, 1, since)
        if self.stop("照片與縮圖處理中", started, chain)["pending_thumbs"] < 1:
            raise RuntimeError("要求停止時縮圖已經全部完成，沒有測到處理中的情境")

        started = self.after_restart("照片與縮圖處理中")
        connection = self.client.websocket()
        time.sleep(1)
        self.stop("WebSocket 連線中", started, during=lambda: [] if (code := close_code(connection)) == "1012" else [f"WebSocket 關閉代碼 {code}"])

        started = self.after_restart("WebSocket 連線中")
        name = next(path.name for path in (self.storage / "incoming").glob("*.jpg") if camera_name(path.name) not in self.broken)
        with self.client.slow_download(name):
            if not self.stop("慢速下載中", started)["cut_requests"]:
                raise RuntimeError("下載沒有拖到等待的上限，沒有測到慢速下載的情境")

        started = self.after_restart("慢速下載中")
        control = self.stop("對照組：直接結束所有程序", started, request=self.force_stop)

        # 目前的版本在異常結束之後不會暫停取件（RISK-28 到 31，由持久化 PR 1 處理），這裡只確認資料仍然完整可讀
        started = self.after_restart("強制結束")
        report = self.as_service("import contextlib, io, sys\nfrom app import settings_cli\nout = io.StringIO()\n"
                                 "with contextlib.redirect_stdout(out):\n    code = settings_cli.main(['mfa-check'])\n"
                                 "sys.stdout.write(f'{code} {out.getvalue().count(chr(91))}')")
        self.rows.append({"scenario": "強制結束：mfa-check", "result": report, "pass": report.startswith("0 "), "problems": []})
        self.stop("強制結束後重新啟動，再正常停止", started)
        return self.summary(control)

    def summary(self, control: dict) -> int:
        print("===== 結果 =====\n情境\t判斷\t符合\t連線等待\t保存\t釋放\t各程序秒數\t代碼\t可取件\t問題")
        for row in self.rows:
            print("\t".join(str(row.get(key, "")) for key in (
                "scenario", "result", "pass", "connections_seconds", "saving_seconds", "release_seconds", "ended_seconds", "codes", "active")) + "\t" + "；".join(row["problems"]))
        if control["result"] != FORCED or control["pass"]:
            print("對照組沒有被認出是強制結束，這次的判斷不可信")
            return 2
        needed = [row for row in self.rows if row is not control]
        wrong = [row for row in needed if not row["pass"]]
        for row in wrong:
            print(f"::error::{row['scenario']}：{row['result']}。{'；'.join(row['problems'])}")
        stops = [row for row in needed if "ended_seconds" in row]
        print(f"正常停止 {sum(row['pass'] for row in stops)}/{len(stops)}，資料核對 {sum(row['pass'] for row in needed) - sum(row['pass'] for row in stops)}/{len(needed) - len(stops)}（不含對照組）")
        return 1 if wrong else 0


def shown(code: "int | None") -> "str | None":
    return None if code is None else str(code) if code < 0x10000 else f"0x{code:08X}"


def safe(text: str) -> str:
    return re.sub(r"(?i)(password|token|code|密碼|取件碼)(\S*[=:：]\s*)\S+", r"\1\2***", text)
