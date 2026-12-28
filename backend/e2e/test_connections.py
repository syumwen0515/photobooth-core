"""後台連線頁：通道狀態更新、中斷提醒、憑證的儲存與清除、平板網址。外網通道與 LINE 以假回應代替。"""

import re

import pytest
from playwright.sync_api import expect

from conftest import confirm_again, log_in

STATUS = "**/api/admin/tunnel/status"
URL = "https://photo.example.com"
STOPPED = {
    "provider": None, "state": "stopped", "public_url": None, "public_base_url": "", "temporary": False,
    "url_changed": False, "attempt": 0, "max_attempts": 10, "retry_in": None, "last_error": None, "checked_at": 1,
}
RUNNING = {**STOPPED, "provider": "ngrok", "state": "running", "public_url": URL, "public_base_url": URL}


@pytest.fixture(scope="module")
def session(browser, server):
    """整個檔案共用一次登入，避免碰到登入次數限制。"""
    context = browser.new_context(base_url=server, locale="zh-TW")
    context.route(re.compile(r"^https?://(?!127\.0\.0\.1[:/])"), lambda route: route.abort())
    log_in(context.new_page())
    state = context.storage_state()
    context.close()
    return state


@pytest.fixture
def admin(new_page, session):
    """通道狀態由 show() 與 refresh() 指定；refresh() 會立刻重新查詢，不必等 30 秒。"""
    page = new_page(viewport={"width": 390, "height": 844}, storage_state=session)
    status = dict(STOPPED)
    page.route(STATUS, lambda route: route.fulfill(json=status) if status else route.abort())

    def show(page_id, **changes):
        status.clear()
        status.update(changes)
        page.goto("about:blank")
        page.goto(f"/admin#{page_id}", wait_until="domcontentloaded")
        page.wait_for_selector(f"#page-{page_id}:visible .wa-card:visible")

    def refresh(**changes):
        status.clear()
        status.update(changes)
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    page.show, page.refresh = show, refresh
    return page


def test_overview_follows_the_tunnel_while_the_page_stays_open(admin):
    admin.show("overview", **RUNNING)
    tile, attention = admin.locator("#ovTiles"), admin.locator("#ovAttention")
    expect(tile).to_contain_text("ngrok · 已啟動")
    expect(tile).to_contain_text(re.compile(r"\d\d:\d\d:\d\d 確認"))
    admin.refresh(**{**RUNNING, "state": "retrying", "public_url": None, "attempt": 1, "retry_in": 15, "last_error": "no network"})
    expect(attention).to_contain_text("第 2／10 次自動重試在 15 秒後（原因：no network）")
    expect(tile).not_to_contain_text("已啟動")
    admin.refresh(**{**RUNNING, "url_changed": True})
    expect(attention).to_contain_text("QR code 已失效")
    admin.refresh()  # 查詢失敗：不能繼續顯示一切正常
    expect(attention).to_contain_text("無法更新外網連線狀態")


def test_tunnel_buttons_follow_the_state(admin):
    admin.show("ngrok", **RUNNING)
    start, stop = admin.locator("#ngrokStartBtn"), admin.locator("#ngrokStopBtn")
    expect(stop).to_have_text("停止")
    expect(start).to_be_hidden()
    expect(admin.locator("#ngrokActions")).to_be_hidden()
    admin.refresh(**{**RUNNING, "state": "retrying", "retry_in": 5})
    expect(start).to_have_text("立即重試")
    expect(stop).to_have_text("停止重試")
    admin.refresh(**{**RUNNING, "state": "stopping"})
    expect(stop).to_be_disabled()
    admin.refresh(**{**STOPPED, "provider": "cloudflare", "state": "starting"})
    expect(start).to_be_disabled()  # 另一個通道正在啟動
    admin.refresh(**STOPPED)
    expect(start).to_be_enabled()
    expect(start).to_have_text("啟動 ngrok")


def test_tunnel_that_will_not_restart_by_itself_says_so(admin):
    start, notice = admin.locator("#ngrokStartBtn"), admin.locator("#ngrokNotice")
    admin.show("ngrok", **RUNNING, auto_recover=True)
    expect(start).to_be_hidden()
    admin.refresh(**RUNNING, auto_recover=False)  # 啟動後改過設定：連線照舊，但要重新確認
    expect(notice).to_contain_text("目前的連線不受影響")
    expect(start).to_have_text("恢復自動重新連線")
    expect(admin.locator("#ngrokStopBtn")).to_be_visible()
    assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth")
    admin.screenshot(path="/tmp/tunnel_reconfirm.png")
    admin.refresh(**{**RUNNING, "state": "unapproved", "public_url": None, "auto_recover": False})
    expect(notice).to_contain_text("請由 admin 重新啟動")
    expect(start).to_have_text("啟動 ngrok")
    admin.screenshot(path="/tmp/tunnel_unapproved.png")
    admin.show("overview", **{**RUNNING, "state": "unapproved", "public_url": None, "auto_recover": False})
    expect(admin.locator("#ovAttention")).to_contain_text("ngrok 沒有執行")
    admin.refresh(**STOPPED, unsaved=True)
    expect(admin.locator("#ovAttention")).to_contain_text("對外連線的紀錄無法寫入磁碟")
    admin.refresh(**STOPPED, unsaved=True, save_problem="disk_full", record_certain=True)
    expect(admin.locator("#ovAttention")).to_contain_text("服務重開後不會自動啟動通道")
    expect(admin.locator("#ovAttention")).to_contain_text("磁碟空間不足")
    admin.refresh(**STOPPED, blocked="damaged")
    expect(admin.locator("#ovAttention")).to_contain_text("執行紀錄已損壞")


@pytest.mark.parametrize("language", ["zh-TW", "en"])
def test_stop_that_is_not_certain_shows_every_risk(admin, language):
    """程序可能還在、紀錄也沒有保存：按下停止後的訊息、連線頁與總覽都要說明兩項，而且可以再按一次停止。"""
    chinese = language == "zh-TW"
    may_run = "可能仍然對外開放" if chinese else "may still be running and letting visitors in"
    may_restart = "可能會再次啟動通道" if chinese else "may start again after a service or server restart"
    disable = "停用這個 Token" if chinese else "disable this token"
    detail = "無法確認 ngrok 已經停止，客人可能仍然連得進來。另外，停止的紀錄無法寫入磁碟"
    uncertain = {**STOPPED, "provider": "ngrok", "state": "unconfirmed", "leftover": True, "unsaved": True,
                 "save_problem": "disk_full", "record_certain": False, "auto_recover": False, "event_may_return": True}
    admin.add_init_script(f"if (location.protocol !== 'about:') localStorage.setItem('pb-lang', '{language}')")
    current = dict(RUNNING, auto_recover=True)

    def stop(route):
        current.clear()
        current.update(uncertain)
        route.fulfill(status=500, json={"detail": detail})

    admin.show("ngrok")
    admin.route(STATUS, lambda route: route.fulfill(json=current))
    admin.route("**/api/admin/ngrok/stop", stop)
    admin.refresh()
    admin.locator("#ngrokStopBtn").click()
    notice = admin.locator("#ngrokNotice")
    for text in (may_run, may_restart, disable):
        expect(notice).to_contain_text(text)
    toast = admin.locator("#toastErrors")
    expect(toast).to_contain_text(detail if chinese else may_run)
    if not chinese:
        expect(toast).to_contain_text(may_restart)
    safe, may_recover = ("不會自動恢復", "仍可能依原本的期限自動恢復") if chinese else ("does not restart", "may still restart automatically")
    expect(admin.locator("#ngrokMode")).to_contain_text(may_recover)
    expect(admin.locator("#ngrokStatus")).to_have_text("無法確認是否已停止" if chinese else "May still be running")
    expect(admin.locator("#ngrokStopBtn")).to_be_enabled()
    expect(admin.locator("#ngrokStopBtn")).to_have_text("停止" if chinese else "Stop")
    assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth")
    admin.screenshot(path=f"/tmp/tunnel_unconfirmed_{language}.png", full_page=True)
    admin.goto("about:blank")
    admin.goto("/admin#overview", wait_until="domcontentloaded")
    expect(admin.locator("#ovTiles")).to_contain_text("ngrok · 無法確認是否已停止" if chinese else "ngrok · May still be running")
    for text in (may_run, may_restart, disable):
        expect(admin.locator("#ovAttention")).to_contain_text(text)
    expect(admin.locator("#eventModeRows")).to_contain_text(may_recover)
    expect(admin.locator("#eventModeRows")).not_to_contain_text(safe)
    assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth")
    admin.screenshot(path=f"/tmp/overview_unconfirmed_{language}.png", full_page=True)


def test_ngrok_settings_are_saved_and_cleared_without_starting(admin):
    admin.show("ngrok", **STOPPED)
    admin.fill("#ngrokTokenInput", "e2e-token-value")
    admin.fill("#ngrokDomainInput", "e2e.example.com")
    admin.refresh(**RUNNING)  # 狀態改變會重新讀取設定，不能蓋掉還沒儲存的內容
    admin.refresh(**STOPPED)
    expect(admin.locator("#ngrokActions")).to_have_attribute("data-unsaved", re.compile("2"))
    admin.click("#ngrokSaveBtn")
    confirm_again(admin)
    expect(admin.locator("#ngrokTokenSaved")).to_be_visible()
    expect(admin.locator("#ngrokTokenInput")).to_have_value("")
    expect(admin.locator("#ngrokDomainInput")).to_have_value("e2e.example.com")
    admin.click("#ngrokClearBtn")
    admin.click("#confirmAcceptBtn")
    expect(admin.locator("#ngrokClearBtn")).to_be_hidden()
    expect(admin.locator("#ngrokTokenSaved")).to_be_hidden()
    expect(admin.locator("#ngrokDomainInput")).to_have_value("")


def test_line_shows_whether_the_credentials_work(admin):
    line = {"configured": True, "webhook_url": "", "from_env": False, "has_stored": True, "signature_rejected": False,
            "verification": {"state": "verified", "name": "風嶺拍貼機", "detail": None, "checked_at": 1}}
    admin.route("**/api/admin/line/config", lambda route: route.fulfill(json=line))
    admin.show("line", **STOPPED)
    expect(admin.locator("#lineStatus")).to_have_text("驗證成功：風嶺拍貼機")
    line["verification"] = {"state": "invalid", "name": None, "detail": "x", "checked_at": 2}
    admin.route("**/api/admin/line/verify", lambda route: route.fulfill(json={"verification": line["verification"]}))
    admin.click("#lineVerifyBtn")
    expect(admin.locator("#lineStatus")).to_have_text("憑證無效")
    expect(admin.locator("#lineNotice")).to_contain_text("請重新填入")
    line.update(from_env=True, has_stored=False)
    admin.show("line", **STOPPED)
    expect(admin.locator("#lineChannelSecret")).to_be_disabled()
    expect(admin.locator("#saveLineConfigBtn")).to_be_hidden()


def test_kiosk_address_prefers_the_public_one(admin):
    admin.show("selfie", **STOPPED)
    expect(admin.locator("#kioskWarning")).to_contain_text("平板不能用")
    admin.refresh(**RUNNING)
    expect(admin.locator("#kioskLink")).to_have_text(f"{URL}/app?kiosk=1")
    expect(admin.locator("#kioskWarning")).to_be_hidden()
