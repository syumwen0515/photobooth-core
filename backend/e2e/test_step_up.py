"""高風險操作的再次驗證：手機版面、中英文、輸入錯誤後重試、同一範圍 10 分鐘內不再詢問，以及子帳號只需要密碼。"""

import re

import pytest
from conftest import ADMIN_PASSWORD, ADMINS, confirm_again, log_in, run_server
from playwright.sync_api import expect

PHONE = {"width": 390, "height": 844}
STAFF_PASSWORD = "staff-e2e-password-1"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with run_server(tmp_path_factory.mktemp("step-up-server")) as url:
        yield url


def _open(page, page_id):
    page.goto("/health/live")  # 換到別頁再開，才會重新載入整頁
    page.goto(f"/admin#{page_id}", wait_until="domcontentloaded")
    page.wait_for_selector(f"#page-{page_id}:visible .wa-card:visible")


def _fits_a_phone(page):
    """視窗置中、完整在畫面內；輸入欄 16px 以上（iPhone 不會自動放大），按鈕容易點到。"""
    box = page.locator("#confirmModal .confirm-dialog").bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"] and box["y"] >= 0
    assert box["y"] + box["height"] <= PHONE["height"]
    assert abs(box["x"] * 2 + box["width"] - PHONE["width"]) <= 2
    for field in ("#confirmPassword", "#confirmCode"):
        assert page.locator(field).evaluate("el => parseFloat(getComputedStyle(el).fontSize)") >= 16
    for target in ("#confirmPassword", "#confirmCode", "#confirmAcceptBtn", "#confirmCancelBtn"):
        assert page.locator(target).bounding_box()["height"] >= 44, target


def test_adding_an_account_asks_once_and_explains_mistakes(new_page):
    page = new_page(viewport=PHONE)
    log_in(page)
    _open(page, "accounts")

    def add(name):
        page.fill("#newUsername", name)
        page.fill("#newPassword", STAFF_PASSWORD)
        page.click("#addAccountBtn")

    add("staff")
    expect(page.locator("#confirmMessage")).to_contain_text("10 分鐘內不必重複輸入")
    _fits_a_phone(page)
    expect(page.locator("#confirmPassword")).to_be_focused()
    page.fill("#confirmPassword", ADMIN_PASSWORD)
    page.keyboard.press("Enter")  # 還缺驗證碼：移到驗證碼欄，不送出
    expect(page.locator("#confirmCode")).to_be_focused()
    page.fill("#confirmCode", "12345")
    page.keyboard.press("Enter")
    expect(page.locator("#confirmExtra")).to_contain_text("驗證碼錯誤")
    expect(page.locator("#confirmCode")).to_have_value("")
    _fits_a_phone(page)
    confirm_again(page)
    expect(page.locator("#toast")).to_have_text("已新增子帳號「staff」")

    add("staff2")  # 同一個範圍 10 分鐘內不再詢問
    expect(page.locator("#toast")).to_have_text("已新增子帳號「staff2」")

    _open(page, "line")  # 另一個範圍要另外驗證；取消就不會執行
    page.fill("#lineChannelSecret", "secret")
    page.fill("#lineAccessToken", "token")
    page.click("#saveLineConfigBtn")
    expect(page.locator("#confirmMessage")).to_contain_text("LINE")
    page.click("#confirmCancelBtn")
    expect(page.locator("#toastErrors")).to_contain_text("沒有執行")
    assert page.request.get("/api/admin/line/config").json()["has_stored"] is False


def test_another_device_has_to_verify_for_itself(new_page):
    first, second = new_page(viewport=PHONE), new_page(viewport=PHONE)
    for page in (first, second):
        log_in(page)
        _open(page, "accounts")
    first.locator(".account-row", has_text="staff2").get_by_role("button", name="刪除").click()
    first.click("#confirmAcceptBtn")
    confirm_again(first)
    expect(first.locator("#toast")).to_have_text("已刪除帳號「staff2」")
    second.fill("#newUsername", "staff3")
    second.fill("#newPassword", STAFF_PASSWORD)
    second.click("#addAccountBtn")
    expect(second.locator("#confirmCode")).to_be_visible()


def test_sensitive_backup_asks_for_every_download(new_page):
    page = new_page(viewport=PHONE, accept_downloads=True)
    log_in(page)
    _open(page, "backup")
    page.locator("label:has(#backupIncludeSensitive)").click()
    page.click("#backupCreateBtn")
    _fits_a_phone(page)
    confirm_again(page)
    page.wait_for_selector("#backupReady:visible")
    for _ in range(2):  # 第二次也要重新驗證
        page.click("#backupDownloadBtn")
        expect(page.locator("#confirmMessage")).to_contain_text("每次下載都要再次驗證")
        with page.expect_download(timeout=60_000) as download:  # 可能要等下一組驗證碼
            confirm_again(page)
        assert download.value.suggested_filename.endswith(".pbbak")
    job_id = page.locator("#backupReady").get_attribute("data-job-id")
    assert page.request.get(f"/api/admin/backup/{job_id}/download").status == 403  # 直接開啟網址沒有用
    page.click("#backupKeyDownloadBtn")
    page.fill("#confirmPassword", ADMIN_PASSWORD)
    page.fill("#confirmCode", "000")
    page.click("#confirmAcceptBtn")
    expect(page.locator("#toastErrors")).to_contain_text("驗證碼錯誤")
    page.click("#backupKeyDownloadBtn")
    with page.expect_download(timeout=60_000) as download:  # 可能要等下一組驗證碼
        confirm_again(page)
    assert download.value.suggested_filename.endswith(".pbkey")


def test_step_up_in_english(new_page):
    page = new_page(viewport=PHONE)
    page.add_init_script("location.protocol === 'http:' && localStorage.setItem('pb-lang', 'en')")
    log_in(page)
    _open(page, "limits")
    field = page.locator("#systemSettingsList input[data-setting-key=login_rate_limit]")
    if field.is_disabled():  # 測試的服務以環境變數固定這一項
        field = page.locator("#systemSettingsList input[data-setting-key]:not([disabled])").first
    field.fill(str(int(field.input_value()) + 1))
    page.click("#saveSystemSettingsBtn")
    dialog = page.locator("#confirmModal")
    expect(dialog).to_contain_text("You will not be asked again for 10 minutes")
    expect(dialog).to_contain_text("The 6 digits your authenticator shows now")
    expect(page.locator("#confirmAcceptBtn")).to_have_text("Verify and continue")
    assert not re.search(r"[\u4e00-\u9fff]", dialog.inner_text())
    _fits_a_phone(page)
    page.fill("#confirmPassword", "not-my-password")
    page.fill("#confirmCode", "000")
    page.click("#confirmAcceptBtn")
    expect(page.locator("#confirmExtra")).to_have_text("Wrong password")
    page.fill("#confirmPassword", ADMIN_PASSWORD)
    page.fill("#confirmCode", "000")
    page.click("#confirmAcceptBtn")
    expect(page.locator("#confirmExtra")).to_have_text("Wrong code. Please try again.")
    confirm_again(page)
    expect(page.locator("#toast")).to_contain_text("Saved")


def test_passwords_need_the_code_too_and_sub_accounts_only_the_password(new_page, server):
    boss = new_page(viewport=PHONE)
    log_in(boss)
    _open(boss, "accounts")
    boss.locator(".account-row", has_text="staff").first.get_by_role("button", name="改密碼").click()
    boss.fill("#pwCurrentInput", ADMIN_PASSWORD)
    boss.fill("#pwInput", STAFF_PASSWORD + "x")
    boss.fill("#pwConfirmInput", STAFF_PASSWORD + "x")
    boss.click("#pwSubmitBtn")
    expect(boss.locator("#pwModalErr")).to_contain_text("請填寫密碼與驗證碼")
    form = boss.locator("#pwForm").bounding_box()
    assert form["x"] >= 0 and form["y"] >= 0 and form["y"] + form["height"] <= PHONE["height"]
    boss.fill("#pwCodeInput", ADMINS[server].totp())
    boss.click("#pwSubmitBtn")
    expect(boss.locator("#toast")).to_contain_text("staff")
    expect(boss.locator("#pwModal")).to_be_hidden()

    staff = new_page(viewport=PHONE)
    staff.goto("/login", wait_until="domcontentloaded")
    staff.fill("#username", "staff")
    staff.fill("#password", STAFF_PASSWORD + "x")
    staff.click("#loginBtn")
    staff.wait_for_selector("#page-overview:visible")
    _open(staff, "accounts")
    expect(staff.locator("#addAccountSection")).to_be_hidden()
    staff.get_by_role("button", name="改密碼").click()
    expect(staff.locator("#pwCodeRow")).to_be_hidden()
    staff.fill("#pwCurrentInput", STAFF_PASSWORD + "x")
    staff.fill("#pwInput", STAFF_PASSWORD)
    staff.fill("#pwConfirmInput", STAFF_PASSWORD)
    staff.click("#pwSubmitBtn")
    expect(staff.locator("#loginBtn")).to_be_visible()
