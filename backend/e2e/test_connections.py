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
        # 頁面進場的位移動畫（0.35 秒）期間，座標有小數誤差，量到的高度會是 43.99997
        page.wait_for_function("id => document.getElementById(id).getAnimations().every(a => a.playState === 'finished')", arg=f"page-{page_id}")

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


@pytest.mark.parametrize("language", ["zh-TW", "en"])
@pytest.mark.parametrize("prefix, page_id", [("ngrok", "ngrok"), ("cf", "cloudflare")])
def test_starting_with_an_unknown_old_process_needs_an_explicit_consent(admin, language, prefix, page_id):
    """兩種通道、中英文、手機寬度：先說明風險；取消時什麼都不送出；確認時只送密碼、驗證碼與看到的狀態。"""
    chinese = language == "zh-TW"
    left = {**STOPPED, "provider": "ngrok", "state": "unconfirmed", "auto_recover": False, "blocked": None, "leftover": True,
            "leftover_kinds": {"unidentified": 1, "foreign": 2, "own": 0}, "leftover_state": "a" * 64}
    up = {**left, "provider": page_id, "state": "running", "public_url": URL, "blocked": "exception", "leftover_state": "b" * 64}
    gone = {**up, "leftover": False, "leftover_kinds": {"unidentified": 0, "foreign": 0, "own": 0}, "leftover_state": None}
    current, sent = dict(left), []

    def answer(after, body):
        def reply(route):
            sent.append((route.request.url.rsplit("/api/admin/", 1)[1], route.request.post_data_json))
            current.update(after)
            route.fulfill(json=body)
        return reply

    def no_overflow(name):
        assert admin.evaluate("document.documentElement.scrollWidth <= innerWidth")
        admin.screenshot(path=f"/tmp/exception_{prefix}_{name}_{language}.png")

    admin.add_init_script(f"if (location.protocol !== 'about:') localStorage.setItem('pb-lang', '{language}')")
    admin.show(page_id, **STOPPED)
    admin.route(STATUS, lambda route: route.fulfill(json=current))
    admin.on("request", lambda request: sent.append(request.url) if request.method != "GET" else None)
    admin.route("**/api/admin/tunnel/exception-start", answer(up, {"active": True, "public_url": URL}))
    admin.route("**/api/admin/tunnel/leftovers/dismiss", answer(gone, {"saved": True}))
    admin.refresh()
    start, dismiss, notice = (admin.locator(f"#{prefix}{name}") for name in ("StartBtn", "DismissBtn", "Notice"))
    modal = admin.locator("#confirmModal")
    expect(notice).to_contain_text("無法辨認，或屬於另一份安裝" if chinese else "cannot be identified, or belongs to another installation")
    expect(dismiss).to_have_text("解除舊程序的警告" if chinese else "Clear old process warning")
    assert dismiss.bounding_box()["height"] >= 44
    no_overflow("card")

    field = admin.locator("#ngrokDomainInput" if prefix == "ngrok" else "#cfHostnameInput")
    if field.is_visible():  # 有還沒儲存的設定：先說明，不能順便存檔
        field.fill("changed.example.com")
        start.click()
        expect(admin.locator("#toastErrors")).to_contain_text("還沒儲存" if chinese else "unsaved")
        expect(modal).to_be_hidden()
        field.fill("")

    start.click()
    expect(modal).to_contain_text("可能同時有多個對外通道" if chinese else "several public tunnels may be open at once")
    expect(modal).to_contain_text("屬於另一份安裝的 2 個" if chinese else "2 from another installation")
    no_overflow("dialog")
    admin.click("#confirmCancelBtn")
    expect(modal).to_be_hidden()
    expect(start).to_be_enabled()
    assert sent == []

    for button, path, state, extra in ((start, "tunnel/exception-start", "a" * 64, {"provider": page_id}),
                                       (dismiss, "tunnel/leftovers/dismiss", "b" * 64, {})):
        button.click()
        admin.fill("#confirmPassword", "typed-password")
        admin.fill("#confirmCode", "123456")
        admin.click("#confirmAcceptBtn")
        expect(modal).to_be_hidden()
        if button is start:
            expect(notice).to_contain_text("例外啟動的" if chinese else "started by exception")
            expect(start).to_be_hidden()  # 解除警告之前不能恢復自動重新連線
            no_overflow("running")
        else:
            expect(start).to_have_text("恢復自動重新連線" if chinese else "Allow automatic restart")
        assert [item for item in sent if isinstance(item, tuple)] == [
            (path, {"password": "typed-password", "code": "123456", "leftover_state": state, **extra})]
        sent.clear()
    expect(dismiss).to_be_hidden()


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
