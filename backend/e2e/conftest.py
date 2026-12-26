"""瀏覽器測試：在暫存資料夾啟動一份真正的服務，用 Chromium 操作頁面。

執行方式見 README「瀏覽器測試」。不在 tests/ 內，一般的 pytest tests 不需要安裝瀏覽器。
"""

import io
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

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


@contextmanager
def run_server(root: Path):
    """storage 固定在程式旁邊，所以複製一份 app/ 到暫存資料夾，不碰開發機上的資料。"""
    shutil.copytree(BACKEND / "app", root / "app", ignore=shutil.ignore_patterns("__pycache__"))
    port = _free_port()
    env = {
        **os.environ, "PB_INITIAL_ADMIN_PASSWORD": ADMIN_PASSWORD, "LOG_DIR": str(root / "logs"),
        "SECURE_COOKIES": "false", "PYTHONIOENCODING": "utf-8",
        "RELOAD_ADMIN_HTML": "false",  # 測試實際送給瀏覽器的壓縮版
        "LOGIN_RATE_LIMIT": "100",  # 所有測試從同一個 IP 登入，預設每分鐘 10 次不夠用
    }
    log_path = root / "server.log"
    with open(log_path, "wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--no-proxy-headers", "--host", "127.0.0.1", "--port", str(port)],
            cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                urllib.request.urlopen(f"{url}/health/live", timeout=2).close()
                break
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail("服務沒有啟動：\n" + log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
                time.sleep(0.2)
        yield url
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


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


def log_in(page) -> None:
    # 外部字型不會載入完成，所以只等 DOM
    page.goto("/login", wait_until="domcontentloaded")
    page.fill("#username", "admin")
    page.fill("#password", ADMIN_PASSWORD)
    page.click("#loginBtn")
    page.wait_for_url("**/admin*", wait_until="domcontentloaded")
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
    headers = {"X-CSRF-Token": api.get("/api/auth/csrf").json()["token"]}
    login = api.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD}, headers=headers)
    assert login.ok, login.text()
    headers = {"X-CSRF-Token": api.get("/api/auth/csrf").json()["token"]}
    file = {"name": "三格.png", "mimeType": "image/png", "buffer": _template_png(3)}
    for response in (
        api.post("/api/admin/templates", multipart={"file": file}, headers=headers),
        api.post("/api/admin/selfie-settings", data={"enabled": True, "kiosk_idle_seconds": 60}, headers=headers),
        api.post("/api/admin/gallery-settings", data={"enabled": True, "watermark_text": "E2E"}, headers=headers),
    ):
        assert response.ok, response.text()
    context.close()
