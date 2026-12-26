"""後台操作防呆：確認視窗、載入失敗、複製、訊息、上傳進度、字數上限、上一頁與同步刪除。"""

import re

import pytest
from playwright.sync_api import expect

from conftest import ADMIN_PASSWORD, photo_file


def _upload(page, *colors) -> None:
    before = page.locator(".inc-card").count()
    page.set_input_files("#incomingUploadFile", [photo_file(color) for color in colors])
    expect(page.locator(".inc-card")).to_have_count(before + len(colors))


def test_delete_dialogs_start_on_cancel_and_say_what_happens(open_admin):
    page = open_admin("photos")
    _upload(page, "teal", "navy")
    count = page.locator(".inc-card").count()
    page.click(".inc-card >> nth=0 >> [data-action=delete]")
    expect(page.locator("#confirmCancelBtn")).to_be_focused()
    expect(page.locator("#confirmAcceptBtn")).to_have_text("刪除照片")
    expect(page.locator("#confirmMessage")).to_contain_text("取件碼會失效")
    page.keyboard.press("Enter")
    expect(page.locator("#confirmModal")).to_be_hidden()
    expect(page.locator(".inc-card")).to_have_count(count)

    page.fill("#incomingSearch", "沒有這張照片")
    expect(page.locator("#incomingGrid")).to_contain_text("找不到符合的照片")
    page.click("#clearIncomingBtn")
    expect(page.locator("#confirmAcceptBtn")).to_have_text(f"刪除 {count} 張照片")
    expect(page.locator("#confirmMessage")).to_contain_text("不是只有目前的搜尋結果")
    page.click("#confirmCancelBtn")


def test_photo_arriving_while_the_list_loads_stays_visible(open_admin):
    held = []

    def hold_first(route):
        if held:
            route.continue_()
        else:
            held.append((route, route.fetch()))  # 舊清單：還沒有接下來上傳的照片

    page = open_admin("photos", lambda page: page.route("**/api/admin/incoming?*", hold_first))
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    before = held[0][1].json()["total"]
    page.set_input_files("#incomingUploadFile", [photo_file("olive")])
    expect(page.locator(".inc-card")).to_have_count(1)
    held[0][0].fulfill(response=held[0][1])
    expect(page.locator(".inc-card")).to_have_count(before + 1)


def test_photos_deleted_by_another_admin_disappear(open_admin):
    first, second = open_admin("photos"), open_admin("photos")
    _upload(first, "maroon")
    name = first.locator(".inc-card").first.get_attribute("data-filename")
    card = second.locator(f'.inc-card[data-filename="{name}"]')
    expect(card).to_be_visible()
    first.click(f'.inc-card[data-filename="{name}"] [data-action=delete]')
    first.click("#confirmAcceptBtn")
    expect(first.locator("#toast")).to_have_text("照片已刪除")
    expect(card).to_have_count(0)


@pytest.mark.parametrize("page_id, url, card, save", [
    ("selfie", "templates", "#templatesCard", None),
    ("ngrok", "ngrok/status", "#ngrokCard", "#ngrokSaveBtn"),
    ("line", "line/config", "#lineCard", "#saveLineConfigBtn"),
    ("limits", "system-settings", "#systemSettingsCard", "#saveSystemSettingsBtn"),
    ("content", "announcement-settings", "#announcementCard", "#saveAnnouncementBtn"),
])
def test_failed_loading_offers_retry_and_blocks_saving(open_admin, page_id, url, card, save):
    page = open_admin(page_id, lambda page: page.route(f"**/api/admin/{url}", lambda route: route.abort()))
    error = page.locator(f"{card} .load-error")
    expect(error).to_be_visible()
    if save:
        assert page.locator(save).evaluate("button => button.closest('[inert]') !== null")
    page.unroute(f"**/api/admin/{url}")
    error.get_by_role("button", name="重試").click()
    expect(error).to_have_count(0)
    if save:
        assert page.locator(save).evaluate("button => button.closest('[inert]') === null")


def test_accounts_that_cannot_be_read_are_reported_on_every_page(open_admin):
    page = open_admin("photos", lambda page: page.route("**/api/admin/accounts", lambda route: route.abort()))
    error = page.locator(".admin-main > .load-error")
    expect(error).to_contain_text("讀不到帳號權限")
    page.unroute("**/api/admin/accounts")
    error.get_by_role("button").click()
    expect(error).to_have_count(0)
    page.select_option("#navSelect", "accounts")
    expect(page.locator("#addAccountBtn")).to_have_text("新增子帳號")


def test_buttons_work_while_other_data_is_still_loading(open_admin):
    page = open_admin("selfie", lambda page: page.route("**/api/admin/fonts", lambda route: None))
    page.click("#saveSelfieBtn")
    expect(page.locator("#toast")).to_be_visible()


def test_copy_says_so_and_falls_back_to_selecting(open_admin):
    no_clipboard = "Object.defineProperty(navigator, 'clipboard', { value: undefined });"
    page = open_admin("selfie", lambda page: page.add_init_script(no_clipboard))
    page.evaluate("document.execCommand = () => true")
    page.click("#copyKioskBtn")
    expect(page.locator("#toast")).to_have_text("已複製")
    page.evaluate("document.execCommand = () => false")
    page.click("#copyKioskBtn")
    expect(page.locator("#toastErrors")).to_contain_text("文字已選取")
    assert "/app?kiosk=1" in page.evaluate("getSelection().toString()")


def test_errors_stay_until_closed_or_tried_again(open_admin):
    page = open_admin("accounts")
    page.fill("#newUsername", "two words")
    page.fill("#newPassword", "long-enough-password")
    page.click("#addAccountBtn")
    error = page.locator("#toastErrors .toast")
    expect(error).to_contain_text("2 到 32 個字")
    page.wait_for_timeout(4600)
    expect(error).to_be_visible()
    page.fill("#newPassword", "short")
    page.fill("#newUsername", "小幫手")
    page.click("#addAccountBtn")
    expect(error).to_have_count(1)  # 重做同一個操作，舊訊息先收起
    expect(error).to_contain_text("至少需要 12 個字元")
    error.get_by_role("button", name="關閉").click()
    expect(error).to_have_count(0)

    page.fill("#newPassword", "long-enough-password")
    page.click("#addAccountBtn")
    expect(page.locator("#toast")).to_have_text("已新增子帳號「小幫手」")
    page.locator(".account-row", has_text="小幫手").get_by_role("button", name="刪除").click()
    page.click("#confirmAcceptBtn")
    expect(page.locator("#toast")).to_have_text("已刪除帳號「小幫手」")


def test_network_failure_is_explained(open_admin):
    page = open_admin("content")
    page.route("**/api/admin/gallery-settings", lambda route: route.abort())
    page.click("#saveGalleryBtn")
    expect(page.locator("#toastErrors")).to_contain_text("網路連線中斷")


def test_background_upload_shows_progress_and_warns_before_leaving(open_admin):
    waiting = []
    page = open_admin("look", lambda page: page.route("**/api/admin/upload-bg", waiting.append))
    page.set_input_files("#bgFile", photo_file())
    expect(page.locator("#uploadFloatPanel")).to_contain_text("teal.jpg")
    for _ in range(50):
        if waiting:
            break
        page.wait_for_timeout(100)
    with page.expect_event("dialog") as dialog:
        page.evaluate("setTimeout(() => location.reload(), 0)")
    assert dialog.value.type == "beforeunload"
    dialog.value.dismiss()
    waiting[0].continue_()
    expect(page.locator("#toast")).to_have_text("首頁底圖已更新")
    expect(page.locator("#bgPreview")).to_be_visible()
    page.click("#deleteBgBtn")
    expect(page.locator("#confirmAcceptBtn")).to_have_text("移除底圖")
    page.click("#confirmAcceptBtn")
    expect(page.locator("#bgPreview")).to_be_hidden()


def test_long_text_is_counted_and_released_after_discarding(open_admin):
    page = open_admin("content")
    save = page.locator("#saveAnnouncementBtn")
    page.fill("#announcementContent", "字" * 801)
    expect(page.locator("#announcementContentCount")).to_contain_text("801/800，超過 1 個字")
    expect(save).to_be_disabled()
    expect(page.locator("#saveIndexTextBtn")).to_be_enabled()
    page.fill("#idxMainTitle", "字" * 31)
    expect(page.locator("#saveIndexTextBtn")).to_be_disabled()

    page.select_option("#navSelect", "photos")
    expect(page.locator("#confirmCancelBtn")).to_have_text("繼續編輯")
    page.click("#confirmAcceptBtn")
    page.select_option("#navSelect", "content")
    expect(page.locator("#announcementContentCount")).to_have_text("0/800")
    expect(save).to_be_enabled()
    expect(page.locator("#saveIndexTextBtn")).to_be_enabled()


def test_back_button_returns_to_the_previous_page(open_admin):
    page = open_admin("overview")
    page.select_option("#navSelect", "photos")
    page.select_option("#navSelect", "content")
    page.select_option("#navSelect", "line")
    page.evaluate("history.back()")
    expect(page.locator("#page-content")).to_be_visible()
    page.evaluate("history.forward()")
    expect(page.locator("#page-line")).to_be_visible()
    page.evaluate("history.back()")

    page.fill("#idxSubtitle", "還沒儲存")
    page.evaluate("history.back()")
    page.click("#confirmCancelBtn")
    expect(page).to_have_url(re.compile("#content$"))
    expect(page.locator("#idxSubtitle")).to_have_value("還沒儲存")
    page.evaluate("history.back()")
    expect(page.locator("#confirmModal")).to_be_visible()
    page.evaluate("history.back()")  # 詢問時再按一次：當成不離開
    expect(page.locator("#confirmModal")).to_be_hidden()
    expect(page).to_have_url(re.compile("#content$"))
    page.evaluate("history.back()")
    page.click("#confirmAcceptBtn")
    expect(page.locator("#page-photos")).to_be_visible()
    page.evaluate("history.forward()")
    expect(page.locator("#page-content")).to_be_visible()

    page.evaluate("location.hash = 'stats'")  # 從網址列輸入
    expect(page.locator("#page-stats")).to_be_visible()
    page.click("#statsResetBtn")
    page.evaluate("history.back()")  # 視窗開著：只關閉視窗
    expect(page.locator("#confirmModal")).to_be_hidden()
    expect(page.locator("#page-stats")).to_be_visible()
    page.evaluate("history.back()")
    expect(page.locator("#page-content")).to_be_visible()


def test_sign_out_stays_visible_on_a_short_laptop_window(open_admin):
    page = open_admin("overview", viewport={"width": 1280, "height": 560})
    expect(page.locator("#logoutBtn")).to_be_in_viewport(ratio=0.95)
    page.locator('.nav-item[data-page="reset"]').scroll_into_view_if_needed()
    expect(page.locator('.nav-item[data-page="reset"]')).to_be_in_viewport(ratio=0.95)
    expect(page.locator("#logoutBtn")).to_be_in_viewport(ratio=0.95)


def test_sub_account_does_not_see_an_empty_system_category(open_admin):
    def as_sub_account(page):
        def answer(route):
            data = route.fetch().json()
            route.fulfill(json={**data, "current": "staff"})
        page.route("**/api/admin/accounts", answer)

    desktop = {"width": 1440, "height": 900}
    page = open_admin("overview", viewport=desktop)
    expect(page.locator("#sidebarUser")).to_contain_text("admin")
    expect(page.locator(".nav-section:visible")).to_have_count(5)
    page = open_admin("overview", prepare=as_sub_account, viewport=desktop)
    expect(page.locator("#sidebarUser")).to_contain_text("staff")
    expect(page.locator(".nav-section:visible")).to_have_count(4)
    expect(page.locator("#navGroup-system")).to_be_hidden()


ADMIN_ONLY = ("access", "limits", "audit", "perf", "backup", "settings", "logs", "reset")
RECORD_MENU = """(() => {
    window.__seen = new Set();
    const look = () => {
        document.querySelectorAll('.nav-item').forEach(el => { if (el.checkVisibility({ visibilityProperty: true })) window.__seen.add(el.dataset.page); });
        requestAnimationFrame(look);
    };
    requestAnimationFrame(look);
})()"""


def _open_with_held_accounts(new_page, admin_session, viewport, page_id="overview"):
    """開啟後台，但先扣住帳號權限的回應，回傳頁面與被扣住的請求。"""
    page = new_page(viewport=viewport, storage_state=admin_session)
    held = []
    page.route("**/api/admin/accounts", held.append)
    page.add_init_script(RECORD_MENU)
    with page.expect_request("**/api/admin/accounts"):
        page.goto(f"/admin#{page_id}", wait_until="domcontentloaded")
    expect(page.locator("#bootScreen")).to_be_visible()
    expect(page.locator(".admin-layout")).to_be_hidden()
    return page, held


@pytest.mark.parametrize("viewport", [{"width": 1440, "height": 900}, {"width": 390, "height": 844}])
def test_sub_account_never_sees_admin_only_pages_while_loading(new_page, admin_session, viewport):
    page, held = _open_with_held_accounts(new_page, admin_session, viewport, "logs")
    data = held[0].fetch().json()
    held[0].fulfill(json={**data, "current": "staff"})
    expect(page.locator("#bootScreen")).to_be_hidden()
    expect(page.locator("#page-overview")).to_be_visible()
    assert not set(page.evaluate("[...window.__seen]")) & set(ADMIN_ONLY)
    for page_id in ADMIN_ONLY:
        assert page.locator(f'#navSelect option[value="{page_id}"]').is_disabled()


def test_admin_gets_every_page_after_the_loading_screen(new_page, admin_session):
    page, held = _open_with_held_accounts(new_page, admin_session, {"width": 1440, "height": 900}, "logs")
    held[0].continue_()
    expect(page.locator("#page-logs")).to_be_visible()
    expect(page.locator(".nav-item:visible")).to_have_count(18)


def test_loading_screen_gives_way_when_permissions_cannot_be_read(new_page, admin_session):
    page, held = _open_with_held_accounts(new_page, admin_session, {"width": 1440, "height": 900})
    held[0].fulfill(status=500, json={"detail": "x"})
    expect(page.locator("#bootScreen")).to_be_hidden()
    expect(page.locator('.load-error[data-load="accounts"]')).to_be_visible()
    expect(page.locator('.nav-item[data-page="logs"]')).to_be_hidden()


def test_loading_screen_gives_way_when_permissions_never_arrive(new_page, admin_session):
    page, _held = _open_with_held_accounts(new_page, admin_session, {"width": 1440, "height": 900})
    # 直接把 10 秒的 CSS 期限快轉到結束
    page.evaluate("""document.getAnimations().filter(a => ['bootHide', 'bootShow'].includes(a.animationName)).forEach(a => a.finish())""")
    expect(page.locator("#bootScreen")).to_be_hidden()
    expect(page.locator("#page-overview")).to_be_visible()
    expect(page.locator('.nav-item[data-page="logs"]')).to_be_hidden()


def test_reset_lists_the_result_in_plain_words(open_admin):
    page = open_admin("reset")
    result = {"ok": True, "message": "", "failed": [], "remaining_previous": [],
              "details": {"gallery_hidden": "已清除", "photo_stats": "已歸零"}}
    page.route("**/api/admin/reset", lambda route: route.fulfill(json=result))
    page.click("#resetBtn")
    expect(page.locator("#confirmMessage")).to_contain_text("系統參數")
    page.fill("#confirmPassword", ADMIN_PASSWORD)
    page.click("#confirmAcceptBtn")
    expect(page.locator("#resetResult")).to_contain_text("公開相簿隱藏清單：已清除")
    expect(page.locator("#resetResult")).to_contain_text("活動統計：已歸零")
