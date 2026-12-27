"""瀏覽器測試：在暫存資料夾啟動一份真正的服務，用 Chromium 操作頁面。

執行方式見 README「瀏覽器測試」。不在 tests/ 內，一般的 pytest tests 不需要安裝瀏覽器。
"""

import base64
import hashlib
import hmac
import io
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import httpx2
import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

BACKEND = Path(__file__).resolve().parents[1]
ADMIN_PASSWORD = "e2e-only-password-1"
EXTERNAL_HOSTS = re.compile(r"^https?://(?!127\.0\.0\.1[:/])")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def time_step() -> int:
    return int(time.time() // 30)


def totp(secret: str, step: int = 0) -> str:
    """手機驗證器的算法（RFC 6238），刻意不使用程式自己的那一份。"""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.digest(key, struct.pack(">Q", step or time_step()), hashlib.sha1)
    offset = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06}"


class Admin:
    """一份服務的 admin：像真人一樣保管驗證器金鑰與復原碼。"""

    def __init__(self, url: str, root: Path, env: dict):
        self.url, self.root, self.env = url, root, env
        self.secret, self.recovery_codes, self.last_step = "", [], 0
        self.process = None

    def start(self) -> None:
        """啟動服務並等到有回應；測試可以結束 process 之後再呼叫一次，等同服務重開。"""
        log_path = self.root / "server.log"
        with open(log_path, "ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--no-proxy-headers", "--host", "127.0.0.1",
                 "--port", self.url.rpartition(":")[2]],
                cwd=self.root, env=self.env, stdout=log, stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 60
        while True:
            try:
                urllib.request.urlopen(f"{self.url}/health/live", timeout=2).close()
                return
            except OSError:
                if self.process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("服務沒有啟動：\n" + log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
                time.sleep(0.2)

    def close(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()

    def cli(self, *args: str) -> str:
        result = subprocess.run(
            [sys.executable, "-m", "app.settings_cli", *args], cwd=self.root, env=self.env,
            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    def setup_code(self) -> str:
        return re.search(r"授權碼：([0-9A-Z-]+)", self.cli("mfa-setup-code"))[1]

    def totp(self) -> str:
        """還沒用過的驗證碼。同一組不能用兩次；伺服器容許手機快 30 秒，所以最多先用到下一組，再來才需要等。"""
        step = max(time_step(), self.last_step + 1)
        while step > time_step() + 1:
            time.sleep(0.5)
        self.last_step = step
        return totp(self.secret, step)

    def second_factor(self) -> dict:
        """不必等待的第二步：驗證碼用過時改用復原碼。"""
        if time_step() > self.last_step or not self.recovery_codes:
            return {"code": self.totp()}
        return {"recovery_code": self.recovery_codes.pop()}

    def set_up(self) -> None:
        with httpx2.Client(base_url=self.url, timeout=30) as client:
            def post(path, **body):
                token = client.get("/api/auth/csrf").json()["token"]
                response = client.post(path, json=body, headers={"X-CSRF-Token": token})
                assert response.status_code == 200, response.text
                return response.json()

            post("/api/auth/login", username="admin", password=ADMIN_PASSWORD)
            post("/api/auth/mfa/setup-code", code=self.setup_code())
            self.secret = post("/api/auth/mfa/setup")["secret"]
            self.recovery_codes = post("/api/auth/mfa/setup/confirm", code=self.totp())["recovery_codes"]


ADMINS: dict[str, Admin] = {}


@contextmanager
def run_server(root: Path, set_up_admin: bool = True, **extra_env: str):
    """storage 固定在程式旁邊，所以複製一份 app/ 到暫存資料夾，不碰開發機上的資料。"""
    shutil.copytree(BACKEND / "app", root / "app", ignore=shutil.ignore_patterns("__pycache__"))
    port = _free_port()
    env = {
        **os.environ, "PB_INITIAL_ADMIN_PASSWORD": ADMIN_PASSWORD, "LOG_DIR": str(root / "logs"),
        "MFA_SECRETS_DIR": str(root / "private"),
        "SECURE_COOKIES": "false", "PYTHONIOENCODING": "utf-8",
        "RELOAD_ADMIN_HTML": "false",  # 測試實際送給瀏覽器的壓縮版
        "LOGIN_RATE_LIMIT": "100",  # 所有測試從同一個 IP 登入，預設每分鐘 10 次不夠用
        **extra_env,
    }
    url = f"http://127.0.0.1:{port}"
    admin = Admin(url, root, env)
    try:
        admin.start()
        ADMINS[url] = admin
        if set_up_admin:
            admin.set_up()
        yield url
    finally:
        admin.close()


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    with run_server(tmp_path_factory.mktemp("server")) as url:
        yield url


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(
            executable_path=os.getenv("E2E_CHROMIUM") or None,
            args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"],
        )
        yield instance
        instance.close()


@pytest.fixture
def new_page(browser, server):
    """開新的瀏覽器環境；外部網站一律不回應，結束時確認沒有腳本錯誤或 CSP 違規。"""
    contexts, problems = [], []

    def create(**options):
        context = browser.new_context(base_url=server, locale="zh-TW", **options)
        context.set_default_timeout(15_000)
        context.route(EXTERNAL_HOSTS, lambda _route: None)
        page = context.new_page()
        page.on("pageerror", lambda error: problems.append(f"{page.url}: {error}"))
        page.on("console", lambda message: problems.append(f"{page.url}: {message.text}")
                if message.type == "error" and "Failed to load resource" not in message.text else None)
        contexts.append(context)
        return page

    yield create
    for context in contexts:
        context.unroute_all(behavior="ignoreErrors")
        context.close()
    assert not problems, "\n".join(problems)


def admin_of(page) -> Admin:
    return ADMINS[re.match(r"https?://[^/]+", page.url)[0]]


def fill_second_factor(page, factor: dict) -> None:
    page.wait_for_selector("#codeForm:visible")
    if "recovery_code" in factor:
        page.click("#recoveryToggle")
    page.fill("#secondCode", *factor.values())
    page.click("#codeForm button[type=submit]")


def confirm_again(page) -> None:
    """再次驗證的視窗：填入密碼與一組新的驗證碼後確認。"""
    page.wait_for_selector("#confirmCode:visible")
    page.fill("#confirmPassword", ADMIN_PASSWORD)
    page.fill("#confirmCode", admin_of(page).totp())
    page.click("#confirmAcceptBtn")


def log_in(page) -> None:
    # 外部字型不會載入完成，所以只等 DOM
    page.goto("/login", wait_until="domcontentloaded")
    page.fill("#username", "admin")
    page.fill("#password", ADMIN_PASSWORD)
    page.click("#loginBtn")
    factor = admin_of(page).second_factor()
    fill_second_factor(page, factor)
    page.wait_for_url("**/admin*", wait_until="domcontentloaded")
    if "recovery_code" in factor:  # 用復原碼登入會先到帳號頁
        page.wait_for_selector("#page-accounts:visible")
        page.goto("about:blank")
        page.goto("/admin", wait_until="domcontentloaded")
    page.wait_for_selector("#page-overview:visible")


@pytest.fixture
def admin_page(new_page):
    page = new_page(viewport={"width": 1440, "height": 900})
    log_in(page)
    return page


@pytest.fixture(scope="session")
def admin_session(browser, server):
    """所有測試共用一次登入，避免碰到登入次數限制。"""
    context = browser.new_context(base_url=server, locale="zh-TW")
    context.route(EXTERNAL_HOSTS, lambda route: route.abort())
    log_in(context.new_page())
    state = context.storage_state()
    context.close()
    return state


@pytest.fixture
def open_admin(new_page, admin_session):
    def open_page(page_id, prepare=lambda page: None, **options):
        page = new_page(**{"viewport": {"width": 390, "height": 844}, "storage_state": admin_session, **options})
        prepare(page)
        page.goto(f"/admin#{page_id}", wait_until="domcontentloaded")
        page.wait_for_selector(f"#page-{page_id}:visible .wa-card:visible")
        return page
    return open_page


def photo_file(color="teal") -> dict:
    buffer = io.BytesIO()
    Image.new("RGB", (300, 200), color).save(buffer, "JPEG")
    return {"name": f"{color}.jpg", "mimeType": "image/jpeg", "buffer": buffer.getvalue()}


def api_log_in(api, url: str) -> dict:
    """不開頁面登入，回傳之後修改資料要帶的標頭。"""
    def headers():
        return {"X-CSRF-Token": api.get("/api/auth/csrf").json()["token"]}

    login = api.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD}, headers=headers())
    assert login.ok, login.text()
    verified = api.post("/api/auth/mfa/verify", data=ADMINS[url].second_factor(), headers=headers())
    assert verified.ok, verified.text()
    return headers()


def _template_png(slots: int) -> bytes:
    image = Image.new("RGBA", (600, 900), (150, 40, 50, 255))
    draw = ImageDraw.Draw(image)
    height = 800 // slots
    for index in range(slots):
        draw.rectangle([50, 40 + index * height, 550, 20 + (index + 1) * height], fill=(0, 0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture(scope="session")
def selfie_event(browser, server):
    """上傳一個三格模板並開放自拍與公開相簿。"""
    context = browser.new_context(base_url=server)
    api = context.request
    headers = api_log_in(api, server)
    file = {"name": "三格.png", "mimeType": "image/png", "buffer": _template_png(3)}
    for response in (
        api.post("/api/admin/templates", multipart={"file": file}, headers=headers),
        api.post("/api/admin/selfie-settings", data={"enabled": True, "kiosk_idle_seconds": 60}, headers=headers),
        api.post("/api/admin/gallery-settings", headers=headers, data={
            "enabled": True, "watermark_text": "E2E", "password": ADMIN_PASSWORD, "code": ADMINS[server].totp()}),
    ):
        assert response.ok, response.text()
    context.close()
