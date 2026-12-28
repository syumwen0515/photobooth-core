"""活動模式：總覽的操作與手機版面，以及真正的服務被強制結束之後，通道有沒有恢復。"""

import os
import re
import sys
import time

import pytest
from playwright.sync_api import expect

from conftest import ADMIN_PASSWORD, ADMINS, api_log_in, run_server

STATUS = "**/api/admin/tunnel/status"
EVENT = "**/api/admin/tunnel/event-mode"
URL = "https://photo.example.com"
SAFE = {
    "provider": "ngrok", "state": "running", "public_url": URL, "public_base_url": URL, "temporary": False,
    "url_changed": False, "attempt": 0, "max_attempts": 10, "retry_in": None, "last_error": None, "checked_at": 1,
    "auto_recover": True, "blocked": None, "mode": "safe", "event_expires_at": None, "event_remaining": None,
    "event_ended": None, "event_unavailable": None, "policy_notice": False, "leftover": False,
}


def _on(seconds):
    return {**SAFE, "mode": "event", "event_remaining": seconds, "event_expires_at": int(time.time()) + seconds}


@pytest.fixture(params=["zh-TW", "en"])
def language(request):
    return request.param


def _no_overflow(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("width", [390, 1280])
def test_overview_shows_the_mode_and_the_time_left(open_admin, language, width):
    status = dict(SAFE, policy_notice=True)

    page = open_admin("overview", lambda page: page.route(STATUS, lambda route: route.fulfill(json=status)),
                      viewport={"width": width, "height": 900})
    if language == "en":
        page.click("#langToggle")
    chinese = language == "zh-TW"
    card = page.locator("#eventModeCard")

    def refresh(**values):
        status.clear()
        status.update(values)
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    expect(page.locator("#eventModeName")).to_have_text("安全模式" if chinese else "Safe mode")
    expect(page.locator("#eventModeNotice")).to_be_visible()
    expect(card).to_contain_text("ngrok · 已啟動" if chinese else "ngrok · Running")
    expect(card).to_contain_text("要由 admin 重新啟動" if chinese else "admin must start it again")
    expect(page.locator("#eventModeEndBtn")).to_be_hidden()
    page.select_option("#eventModeHours", "custom")
    expect(page.locator("#eventModeCustom")).to_be_visible()
    _no_overflow(page)
    if width < 760:
        assert page.locator("#eventModeOpenBtn").bounding_box()["height"] >= 44
    card.screenshot(path=f"/tmp/event_safe_{language}_{width}.png")
    refresh(**_on(5 * 3600 + 12 * 60))
    expect(page.locator("#eventModeName")).to_have_text("活動模式" if chinese else "Event mode")
    expect(card).to_contain_text("5 小時 12 分" if chinese else "5 h 12 min")
    expect(card).to_contain_text("到期不會中斷執行中的通道" if chinese else "a running tunnel is not interrupted")
    expect(page.locator("#eventModeEndBtn")).to_be_visible()
    expect(page.locator("#eventModeNotice")).to_be_hidden()
    _no_overflow(page)
    card.screenshot(path=f"/tmp/event_on_{language}_{width}.png")
    refresh(**{**SAFE, "event_ended": "expired"})
    expect(card).to_contain_text("到期" if chinese else "time was up")
    refresh(**{**SAFE, "state": "unapproved", "public_url": None, "auto_recover": False, "blocked": "crashed", "event_unavailable": "no_tunnel"})
    expect(page.locator("#ovAttention")).to_contain_text("上次服務沒有正常結束" if chinese else "did not shut down normally")
    expect(page.locator("#eventModeControls")).to_be_hidden()
    refresh(**{**SAFE, "state": "unconfirmed", "public_url": None, "auto_recover": False, "leftover": True})
    expect(page.locator("#ovAttention")).to_contain_text("可能仍然對外開放" if chinese else "may still be running and letting visitors in")


def test_opening_asks_for_password_and_code_every_time(open_admin):
    status, sent = dict(SAFE), []

    def answer(route):
        sent.append((route.request.method, route.request.post_data_json if route.request.method == "POST" else None))
        extended = status["mode"] == "event"
        status.update(_on(sent[-1][1]["minutes"] * 60) if route.request.method == "POST" else SAFE)
        route.fulfill(json={"extended": extended, "minutes": 0})

    def prepare(page):
        page.route(STATUS, lambda route: route.fulfill(json=status))
        page.route(EVENT, answer)

    page = open_admin("overview", prepare)
    for hours, minutes in (("8", 480), ("custom", 90)):
        page.select_option("#eventModeHours", hours)
        if hours == "custom":
            page.fill("#eventModeCustom", "25")
            page.click("#eventModeOpenBtn")
            expect(page.locator("#confirmModal")).to_be_hidden()  # 超過 24 小時不送出
            page.fill("#eventModeCustom", "1.5")
        page.click("#eventModeOpenBtn")
        page.fill("#confirmPassword", "typed-password")
        page.fill("#confirmCode", "123456")
        page.click("#confirmAcceptBtn")
        expect(page.locator("#eventModeOpenBtn")).to_have_text("延長期限")
        expect(page.locator("#eventModeOpenBtn")).to_be_enabled()
        assert sent[-1] == ("POST", {"password": "typed-password", "code": "123456", "minutes": minutes})
    page.click("#eventModeEndBtn")
    page.click("#confirmAcceptBtn")
    expect(page.locator("#eventModeName")).to_have_text("安全模式")
    assert sent[-1][0] == "DELETE"


@pytest.mark.parametrize("page_id, summary", [("ngrok", "#ngrokMode"), ("cloudflare", "#cfMode")])
def test_connection_pages_show_the_mode(open_admin, page_id, summary):
    status = _on(3600)
    page = open_admin(page_id, lambda page: page.route(STATUS, lambda route: route.fulfill(json=status)))
    expect(page.locator(summary)).to_contain_text(re.compile("活動模式：剩餘 1 小時 0 分|活動模式：剩餘 0 小時 59 分"))
    _no_overflow(page)
    page.screenshot(path=f"/tmp/event_{page_id}.png")
    page.locator(f"#page-{page_id} [data-goto=overview]").click()
    expect(page.locator("#eventModeCard")).to_be_visible()


FAKE_CLOUDFLARED = f"""#!{sys.executable}
import http.server, sys
if '--version' in sys.argv:
    print('cloudflared version 2026.1.0'); sys.exit()
class Ready(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
    def log_message(self, *_args): pass
server = http.server.HTTPServer(('127.0.0.1', 0), Ready)
print(f'2026-01-01T00:00:00Z INF Starting metrics server on 127.0.0.1:{{server.server_port}}/metrics', flush=True)
print('2026-01-01T00:00:00Z INF |  https://event-mode-test.trycloudflare.com  |', flush=True)
print('2026-01-01T00:00:00Z INF Registered tunnel connection', flush=True)
server.serve_forever()
"""


@pytest.mark.skipif(os.name == "nt", reason="代替 cloudflared 的程式需要 Linux 的執行方式")
def test_real_service_after_a_forced_stop(tmp_path, playwright_api):
    """真正的服務、真正的再次驗證，只有 cloudflared 是假的（連線與程序的行為相同）。"""
    binary = tmp_path / "cloudflared"
    binary.write_text(FAKE_CLOUDFLARED, encoding="utf-8")
    binary.chmod(0o755)
    root = tmp_path / "service"
    root.mkdir()
    with run_server(root, CLOUDFLARED_PATH=str(binary)) as url:
        admin = ADMINS[url]
        api = playwright_api(url)
        headers = api_log_in(api, url)

        def send(method, path, **data):
            response = api.fetch(f"/api/admin/{path}", method=method, headers=headers, data=data or None)
            assert response.ok, response.text()

        def status(state):
            deadline = time.monotonic() + 40
            while True:
                found = api.get("/api/admin/tunnel/status").json()
                if found["state"] == state or time.monotonic() > deadline:
                    assert found["state"] == state, found
                    return found
                time.sleep(0.5)

        def restart(end):
            nonlocal headers
            leftover = tunnel_pids(binary)
            assert len(leftover) == 1
            if end == "kill":
                admin.process.kill()
                admin.process.wait()
                assert tunnel_pids(binary) == leftover  # 通道程序沒有跟著結束
            else:
                admin.close()
            admin.start()
            headers = api_log_in(api, url)
            return leftover

        def verify_again():
            send("POST", "step-up", scope="connections", password=ADMIN_PASSWORD, code=admin.totp())

        verify_again()
        send("POST", "cloudflare/start")
        assert status("running")["mode"] == "safe"
        restart("close")
        status("running")  # 正常重開會恢復
        restart("kill")
        found = status("unapproved")
        assert found["blocked"] == "crashed" and not tunnel_pids(binary)  # 安全模式：不恢復，也不留下舊的通道
        verify_again()
        send("POST", "cloudflare/start")
        send("POST", "tunnel/event-mode", minutes=30, password=ADMIN_PASSWORD, code=admin.totp())
        old = restart("kill")
        found = status("running")
        assert found["mode"] == "event" and 0 < found["event_remaining"] <= 1800
        assert len(tunnel_pids(binary)) == 1 and tunnel_pids(binary) != old
        send("POST", "cloudflare/stop")
        assert status("stopped")["mode"] == "safe" and not tunnel_pids(binary)
        actions = [entry["action"] for entry in api.get("/api/admin/audit-log?limit=100").json()["entries"]]
        for action in ("自動恢復對外通道", "沒有自動恢復對外通道", "開啟或延長活動模式", "活動模式結束", "結束上次留下的通道程序"):
            assert action in actions


def tunnel_pids(binary):
    found = set()
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as file:
                    if str(binary).encode() in file.read().split(b"\0"):
                        found.add(int(entry))
            except OSError:
                pass
    return found


@pytest.fixture
def playwright_api(browser):
    contexts = []

    def connect(url):
        contexts.append(browser.new_context(base_url=url))
        return contexts[-1].request
    yield connect
    for context in contexts:
        context.close()
