"""兩步驟驗證：admin 首次設定、每天登入、用復原碼換手機，以及子帳號自己開啟與關閉。

自己啟動一份還沒設定過的服務；測試依序進行，後面的測試使用前面設定好的 admin。
"""

import re

import pytest
from conftest import ADMIN_PASSWORD, ADMINS, admin_of, fill_second_factor, run_server, totp
from playwright.sync_api import expect

PHONE = {"width": 390, "height": 844}
STAFF_PASSWORD = "staff-e2e-password-1"
NO_SIDEWAYS_SCROLL = "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
QR_DRAWN = """id => { const c = document.getElementById(id), d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
    let dark = 0; for (let i = 0; i < d.length; i += 4) if (d[i] < 128 && d[i + 3] > 0) dark++;
    const share = dark / (c.width * c.height); return share > 0.2 && share < 0.7; }"""


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with run_server(tmp_path_factory.mktemp("mfa-server"), set_up_admin=False) as url:
        yield url


def _password(page, username="admin", password=ADMIN_PASSWORD):
    page.goto("/login", wait_until="domcontentloaded")
    page.fill("#username", username)
    page.fill("#password", password)
    page.click("#loginBtn")


def _save_codes(page, button, tmp_path):
    with page.expect_download() as download:
        page.click(button)
    download.value.save_as(tmp_path / "codes.txt")
    codes = re.findall(r"^[0-9A-Z]{5}-[0-9A-Z]{5}$", (tmp_path / "codes.txt").read_text(encoding="utf-8"), re.M)
    assert len(set(codes)) == 10
    return codes


def test_first_setup_on_a_phone(new_page, tmp_path):
    page = new_page(viewport=PHONE, accept_downloads=True)
    error = page.locator("#errorMsg")
    _password(page)
    expect(page.locator("#setupCodeForm")).to_contain_text("mfa-setup-code")
    assert page.request.get("/api/admin/stats").status == 401  # 只有密碼還不能使用後台
    page.fill("#setupCode", "0000-0000-0000")
    page.click("#setupCodeForm button[type=submit]")
    expect(error).to_contain_text("設定授權碼")

    admin = admin_of(page)
    code = admin.setup_code()
    page.reload(wait_until="domcontentloaded")  # 重新整理後留在同一步，不必重新輸入密碼
    expect(page.locator("#setupCodeForm")).to_be_visible()
    page.fill("#setupCode", code.lower())
    page.click("#setupCodeForm button[type=submit]")
    expect(page.locator("#setupKey")).to_have_text(re.compile(r"[A-Z2-7]{32}"))
    key = page.inner_text("#setupKey")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#setupKey")).to_have_text(key)
    assert page.evaluate(QR_DRAWN, "setupQr") and page.evaluate(NO_SIDEWAYS_SCROLL)
    page.fill("#enrollCode", "12345")
    page.click("#enrollForm button[type=submit]")
    expect(error).to_contain_text("驗證碼錯誤")

    admin.secret = key.replace(" ", "")
    page.fill("#enrollCode", admin.totp())
    page.click("#enrollForm button[type=submit]")
    expect(page.locator("#recoveryList li")).to_have_count(10)
    assert page.evaluate(NO_SIDEWAYS_SCROLL)
    admin.recovery_codes = _save_codes(page, "#recoveryDownload", tmp_path)
    page.click("#recoveryForm button[type=submit]")
    expect(page.locator("#recoveryForm")).to_be_visible()  # 沒有勾選已保存
    page.check("#recoverySaved")
    page.click("#recoveryForm button[type=submit]")
    page.wait_for_selector("#page-overview:visible")


def test_a_code_signs_in_only_once(new_page, server):
    admin = ADMINS[server]
    page = new_page(viewport=PHONE)
    _password(page)
    code = admin.totp()
    fill_second_factor(page, {"code": code})
    page.wait_for_selector("#page-overview:visible")
    again = new_page(viewport=PHONE)
    _password(again)
    fill_second_factor(again, {"code": code})
    expect(again.locator("#errorMsg")).to_contain_text(re.compile("已經使用過.*等待驗證器產生新的驗證碼"))
    again.click("#codeForm .mfa-cancel")
    expect(again.locator("#loginForm")).to_be_visible()
    again.reload(wait_until="domcontentloaded")
    expect(again.locator("#codeForm")).to_be_hidden()


def test_recovery_code_leads_to_replacing_the_phone(new_page, server, tmp_path):
    admin = ADMINS[server]
    page = new_page(viewport=PHONE, accept_downloads=True)
    _password(page)
    fill_second_factor(page, {"recovery_code": admin.recovery_codes.pop()})
    page.wait_for_selector("#page-accounts:visible")
    page.route("**/api/admin/mfa", lambda route: route.fulfill(status=503, json={"detail": ""}))
    page.reload(wait_until="domcontentloaded")
    retry = page.locator('.load-error[data-load="mfa"] button')
    expect(retry).to_be_visible()  # 讀不到狀態時要說明並能重試
    page.unroute("**/api/admin/mfa")
    retry.click()
    expect(page.locator("#mfaStatus")).to_contain_text("9")
    expect(page.locator("#mfaDisableBtn")).to_be_hidden()  # admin 不能關閉
    page.click("#mfaEnrollBtn")
    expect(page.locator("#mfaSecondRow")).to_be_hidden()  # 剛用復原碼登入，不必再用掉一組
    page.fill("#mfaPassword", "wrong-password")
    page.click("#mfaSubmitBtn")
    expect(page.locator("#mfaErr")).to_be_visible()
    page.fill("#mfaPassword", ADMIN_PASSWORD)
    page.click("#mfaSubmitBtn")
    expect(page.locator("#mfaKey")).to_have_text(re.compile(r"[A-Z2-7]{32}"))
    assert page.evaluate(QR_DRAWN, "mfaQr") and page.evaluate(NO_SIDEWAYS_SCROLL)
    secret, old = page.inner_text("#mfaKey").replace(" ", ""), admin.recovery_codes
    assert secret != admin.secret
    page.fill("#mfaNewCode", totp(secret))

    def slow_reply(route):
        # 伺服器已經換掉復原碼，回覆還沒到：這時關掉視窗就永遠看不到新的復原碼
        response = route.fetch()
        page.keyboard.press("Escape")
        page.mouse.click(5, 5)
        expect(page.locator("#mfaCancelBtn")).to_be_disabled()
        route.fulfill(response=response)

    page.route("**/api/admin/mfa/enroll/confirm", slow_reply)
    page.click("#mfaSubmitBtn")
    expect(page.locator("#mfaCodes li")).to_have_count(10)
    page.keyboard.press("Escape")
    expect(page.locator("#mfaCodes")).to_be_visible()  # 復原碼只顯示一次，不能不小心關掉
    admin.secret, admin.recovery_codes = secret, _save_codes(page, "#mfaDownloadBtn", tmp_path)
    page.click("#mfaSubmitBtn")
    expect(page.locator("#mfaModal")).to_be_hidden()
    expect(page.locator("#mfaStatus")).to_contain_text("10")
    expect(page.locator("#liveOffline")).to_be_hidden()

    other = new_page(viewport=PHONE)
    _password(other)
    fill_second_factor(other, {"recovery_code": old[0]})
    expect(other.locator("#errorMsg")).to_contain_text("驗證碼錯誤")


def test_sub_account_turns_it_on_and_off_and_admin_resets_it(new_page, server):
    admin = ADMINS[server]
    boss = new_page(viewport={"width": 1440, "height": 900})
    _password(boss)
    fill_second_factor(boss, {"recovery_code": admin.recovery_codes.pop()})
    boss.wait_for_selector("#page-accounts:visible")
    token = boss.request.get("/api/auth/csrf").json()["token"]
    verified = boss.request.post("/api/admin/step-up", headers={"X-CSRF-Token": token},
                                 data={"scope": "accounts", "password": ADMIN_PASSWORD, "code": admin.totp()})
    assert verified.ok, verified.text()
    added = boss.request.post("/api/admin/accounts", data={"username": "staff", "password": STAFF_PASSWORD},
                              headers={"X-CSRF-Token": token})
    assert added.ok, added.text()

    page = new_page(viewport=PHONE)
    _password(page, "staff", STAFF_PASSWORD)
    page.wait_for_selector("#page-overview:visible")  # 子帳號沒開啟時和以前一樣

    def turn_on():
        page.goto("about:blank")
        page.goto("/admin#accounts", wait_until="domcontentloaded")
        page.click("#mfaEnrollBtn")
        page.fill("#mfaPassword", STAFF_PASSWORD)
        page.click("#mfaSubmitBtn")
        expect(page.locator("#mfaKey")).to_have_text(re.compile(r"[A-Z2-7]{32}"))
        page.fill("#mfaNewCode", totp(page.inner_text("#mfaKey").replace(" ", "")))
        page.click("#mfaSubmitBtn")
        expect(page.locator("#mfaCodes li")).to_have_count(10)
        codes = page.locator("#mfaCodes li").all_inner_texts()
        page.click("#mfaSubmitBtn")
        return codes

    codes = turn_on()
    page.click("#mfaDisableBtn")
    page.fill("#mfaPassword", STAFF_PASSWORD)
    page.click("#mfaRecoveryToggle")
    page.fill("#mfaSecond", codes[0])
    page.click("#mfaSubmitBtn")
    page.wait_for_url("**/login?reason=mfa*", wait_until="domcontentloaded")
    expect(page.locator("#loginNotice")).to_contain_text("兩步驟驗證已關閉")

    _password(page, "staff", STAFF_PASSWORD)
    page.wait_for_selector("#page-overview:visible")
    turn_on()
    boss.reload(wait_until="domcontentloaded")
    boss.locator("#page-accounts").get_by_role("button", name="重設兩步驟驗證").click()
    boss.fill("#mfaPassword", ADMIN_PASSWORD)
    if boss.locator("#mfaSecondRow").is_visible():
        boss.click("#mfaRecoveryToggle")
        boss.fill("#mfaSecond", admin.recovery_codes.pop())
    boss.click("#mfaSubmitBtn")
    expect(boss.locator("#mfaModal")).to_be_hidden()
    page.wait_for_url(re.compile("reason=expired"), wait_until="domcontentloaded")  # 開著的頁面立即登出
    _password(page, "staff", STAFF_PASSWORD)
    page.wait_for_selector("#page-overview:visible")


def test_every_step_in_english(new_page, server):
    admin = ADMINS[server]
    page = new_page(viewport=PHONE)
    page.add_init_script("localStorage.setItem('pb-lang', 'en')")
    _password(page)
    form = page.locator("#codeForm")
    expect(form).to_contain_text("authenticator app")
    page.fill("#secondCode", "12345")
    page.click("#codeForm button[type=submit]")
    expect(page.locator("#errorMsg")).to_have_text("Wrong code. Please try again.")
    page.click("#recoveryToggle")
    expect(form).to_contain_text("Enter a recovery code")
    page.fill("#secondCode", admin.recovery_codes.pop())
    page.click("#codeForm button[type=submit]")
    page.wait_for_selector("#page-accounts:visible")
    page.click("#mfaRegenerateBtn")
    card = page.locator("#mfaForm")
    expect(card).to_contain_text("Use a recovery code")
    assert not re.search(r"[\u4e00-\u9fff]", page.locator("#mfaModal").inner_text() + page.locator("#mfaCard").inner_text())
