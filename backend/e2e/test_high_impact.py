"""影響大的操作在畫面上的樣子：子帳號看不到不能用的按鈕、開啟公開相簿與批次刪除要再次驗證、備份名稱，以及手機與桌面的下載。"""

import re

import httpx2
import pytest
from conftest import ADMIN_PASSWORD, ADMINS, confirm_again, log_in, photo_file, run_server
from playwright.sync_api import expect

PHONE = {"width": 390, "height": 844}
STAFF_PASSWORD = "staff-e2e-password-1"
CHINESE = re.compile(r"[\u4e00-\u9fff]")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with run_server(tmp_path_factory.mktemp("high-impact-server")) as url:
        with httpx2.Client(base_url=url, timeout=60) as api:
            def send(path, **body):
                token = api.get("/api/auth/csrf").json()["token"]
                response = api.post(path, json=body, headers={"X-CSRF-Token": token})
                assert response.status_code == 200, response.text

            boss = ADMINS[url]
            send("/api/auth/login", username="admin", password=ADMIN_PASSWORD)
            send("/api/auth/mfa/verify", **boss.second_factor())
            send("/api/admin/step-up", scope="accounts", password=ADMIN_PASSWORD, code=boss.totp())
            send("/api/admin/accounts", username="staff", password=STAFF_PASSWORD)
        yield url


def _open(page, page_id):
    page.goto("/health/live")  # 換到別頁再開，才會重新載入整頁
    page.goto(f"/admin#{page_id}", wait_until="domcontentloaded")
    page.wait_for_selector(f"#page-{page_id}:visible .wa-card:visible")


def _no_sideways_scroll(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.fixture
def staff(new_page):
    page = new_page(viewport=PHONE)
    page.goto("/login", wait_until="domcontentloaded")
    page.fill("#username", "staff")
    page.fill("#password", STAFF_PASSWORD)
    page.click("#loginBtn")
    page.wait_for_selector("#page-overview:visible")
    return page


def test_sub_account_sees_only_what_it_can_use(staff):
    for page_id, prefix in (("ngrok", "ngrok"), ("cloudflare", "cf")):
        _open(staff, page_id)
        expect(staff.locator(f"#{prefix}Notice")).to_contain_text("只有 admin 能啟動對外連線")
        expect(staff.locator(f"#{prefix}StartBtn")).to_be_hidden()
    _open(staff, "content")
    expect(staff.locator("#galleryAdminHint")).to_be_visible()
    expect(staff.locator("#galleryEnabled")).to_be_disabled()
    _no_sideways_scroll(staff)

    _open(staff, "photos")
    expect(staff.locator("#clearIncomingBtn")).to_be_hidden()
    staff.set_input_files("#incomingUploadFile", [photo_file(color) for color in ("teal", "navy", "olive", "maroon")])
    expect(staff.locator(".inc-card")).to_have_count(4)
    staff.click("#incomingSelectBtn")
    staff.locator(".inc-card").nth(0).click()
    staff.locator(".inc-card").nth(1).click()
    for password, left in (("not-my-password", 4), (STAFF_PASSWORD, 2)):
        staff.click("#incomingDeletePickedBtn")
        expect(staff.locator("#confirmCodeRow")).to_be_hidden()  # 沒有開啟兩步驟驗證：只要密碼
        staff.fill("#confirmPassword", password)
        staff.click("#confirmAcceptBtn")
        expect(staff.locator(".inc-card")).to_have_count(left)
    staff.locator(".inc-card [data-action=delete]").first.click()  # 單張維持原本的確認，不必輸入密碼
    expect(staff.locator("#confirmPassword")).to_be_hidden()
    staff.click("#confirmAcceptBtn")
    expect(staff.locator(".inc-card")).to_have_count(1)
    staff.locator(".inc-card [data-action=delete]").click()  # 最後一張只有 admin 能刪
    staff.click("#confirmAcceptBtn")
    expect(staff.locator("#toastErrors")).to_contain_text("子帳號不能刪除最後一張照片")
    expect(staff.locator(".inc-card")).to_have_count(1)


def _pick_whole_page(page, count):
    """後台列表改成 count 張不存在的照片，再全選。"""
    page.click("#incomingSelectBtn")
    listing = page.request.get("/api/admin/incoming").json()
    many = [{"filename": f"{index}.jpg", "code": "ABC123", "gallery_hidden": False} for index in range(count)]
    page.route("**/api/admin/incoming?*", lambda route: route.fulfill(json={**listing, "photos": many, "count": count, "total": count}))
    page.route("**/api/admin/incoming/thumb/**", lambda route: route.abort())
    page.fill("#incomingSearch", "jpg")
    expect(page.locator(".inc-card")).to_have_count(count)
    page.click("#incomingPickPageBtn")


def test_sub_account_is_told_the_limit_before_typing_a_password(staff):
    _open(staff, "photos")
    _pick_whole_page(staff, 51)
    staff.click("#incomingDeletePickedBtn")
    expect(staff.locator("#toastErrors")).to_contain_text("子帳號 10 分鐘內最多刪除 50 張照片")
    expect(staff.locator("#confirmModal")).to_be_hidden()
    staff.screenshot(path="/tmp/staff_limit.png")
    _no_sideways_scroll(staff)


def test_opening_the_gallery_asks_and_closing_does_not(new_page, staff):
    page = new_page(viewport=PHONE)
    log_in(page)
    _open(page, "content")

    def saved():
        return page.request.get("/api/admin/gallery-settings").json()["enabled"]

    toggle = page.locator("label:has(#galleryEnabled)")
    toggle.click()
    page.click("#saveGalleryBtn")
    expect(page.locator("#confirmMessage")).to_contain_text("任何人都看得到")
    page.click("#confirmCancelBtn")
    assert saved() is False
    page.click("#saveGalleryBtn")
    confirm_again(page)
    expect(page.locator("#toast")).to_contain_text("已儲存")
    assert saved() is True

    _open(staff, "content")  # 子帳號可以關閉，關閉後不能自己再打開
    expect(staff.locator("#galleryAdminHint")).to_be_hidden()
    staff.locator("label:has(#galleryEnabled)").click()
    staff.click("#saveGalleryBtn")
    expect(staff.locator("#galleryAdminHint")).to_be_visible()
    expect(staff.locator("#galleryEnabled")).to_be_disabled()
    assert saved() is False


def test_failed_save_keeps_the_typed_watermark_and_shows_a_closed_gallery(new_page):
    page = new_page(viewport=PHONE)
    log_in(page)
    _open(page, "content")
    if not page.locator("#galleryEnabled").is_checked():
        page.locator("label:has(#galleryEnabled)").click()
        page.click("#saveGalleryBtn")
        confirm_again(page)
        expect(page.locator("#toast")).to_contain_text("已儲存")
    page.fill("#galleryWatermark", "還沒儲存的文字")
    page.route("**/api/admin/gallery-settings", lambda route: route.fulfill(status=503, json={"detail": "忙碌中"})
               if route.request.method == "POST" else route.fallback())
    page.click("#saveGalleryBtn")
    expect(page.locator("#toastErrors")).to_contain_text("忙碌中")
    expect(page.locator("#galleryWatermark")).to_have_value("還沒儲存的文字")
    expect(page.locator("#galleryEnabled")).to_be_checked()
    page.unroute("**/api/admin/gallery-settings")

    token = page.request.get("/api/auth/csrf").json()["token"]  # 另一個分頁關閉了相簿
    page.request.post("/api/admin/gallery-settings", data={"enabled": False, "watermark_text": "原本的"}, headers={"X-CSRF-Token": token})
    page.click("#saveGalleryBtn")
    expect(page.locator("#galleryEnabled")).not_to_be_checked()
    expect(page.locator("#galleryWatermark")).to_have_value("還沒儲存的文字")


def test_gallery_cannot_be_changed_while_it_is_being_saved(new_page):
    """回應很慢時切換開關，畫面不能把沒送出的狀態當成已儲存。"""
    page = new_page(viewport=PHONE)
    log_in(page)
    _open(page, "content")
    held = []
    page.route("**/api/admin/gallery-settings", lambda route: held.append(route) if route.request.method == "POST" else route.fallback())
    page.fill("#galleryWatermark", "儲存中的文字")
    before = page.locator("#galleryEnabled").is_checked()
    page.click("#saveGalleryBtn")
    expect(page.locator("#galleryEnabled")).to_be_disabled()
    expect(page.locator("#galleryWatermark")).to_be_disabled()
    page.wait_for_timeout(300)
    held[0].continue_()
    expect(page.locator("#toast")).to_contain_text("已儲存")
    expect(page.locator("#galleryEnabled")).to_be_enabled()
    expect(page.locator("#galleryWatermark")).to_be_enabled()
    saved = page.request.get("/api/admin/gallery-settings").json()
    assert saved == {"enabled": before, "watermark_text": "儲存中的文字"} and page.locator("#galleryEnabled").is_checked() == before


def test_password_made_of_spaces_can_be_confirmed(new_page):
    page = new_page(viewport=PHONE)
    log_in(page)
    _open(page, "backup")
    page.route("**/api/admin/backup", lambda route: route.fulfill(status=503, json={"detail": "忙碌中"}))
    page.click("#backupCreateBtn")
    page.fill("#confirmPassword", " " * 12)
    page.click("#confirmAcceptBtn")
    expect(page.locator("#confirmCode")).to_be_focused()  # 只差驗證碼
    page.fill("#confirmCode", "123456")
    with page.expect_request("**/api/admin/backup") as sent:
        page.click("#confirmAcceptBtn")
    assert sent.value.post_data_json["password"] == " " * 12


def test_too_many_picked_photos_are_split_by_the_user(new_page):
    page = new_page(viewport=PHONE)
    log_in(page)
    _open(page, "photos")
    sent = []
    page.on("request", lambda request: sent.append(request.url) if "incoming/delete" in request.url else None)
    _pick_whole_page(page, 501)
    page.click("#incomingDeletePickedBtn")
    expect(page.locator("#toastErrors")).to_contain_text("一次最多刪除 500 張")
    expect(page.locator("#confirmModal")).to_be_hidden()
    assert sent == []


def _phone(user_agent, width, height):
    return {"viewport": {"width": width, "height": height}, "user_agent": user_agent, "is_mobile": True, "has_touch": True}


DEVICES = {
    "iphone": _phone("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                     "Version/18.0 Mobile/15E148 Safari/604.1", 393, 852),
    "android": _phone("Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/143.0.0.0 Mobile Safari/537.36", 412, 915),
    "desktop": {"viewport": {"width": 1280, "height": 800}},
}


@pytest.mark.parametrize("device", list(DEVICES))
def test_backup_download_uses_one_request_and_asks_again_after_an_interruption(new_page, device, tmp_path):
    """以 Chromium 模擬螢幕與瀏覽器識別；真正的 iPhone Safari 仍要在手機上確認。"""
    page = new_page(accept_downloads=True, **DEVICES[device])
    steps = []  # 瀏覽器不會把檔案下載列為一般請求，所以授權看請求、下載看下載事件
    page.on("request", lambda request: steps.append("授權") if request.url.endswith("/download") else None)
    page.on("download", lambda _download: steps.append("下載"))
    log_in(page)
    _open(page, "backup")
    expect(page.locator("#backupKindActivity")).to_be_checked()
    earlier = page.request.get("/api/admin/backup/status").json()["job"]  # 前一個裝置留下的備份；畫面可能還沒讀到，所以問伺服器
    page.click("#backupCreateBtn")
    expect(page.locator("#confirmMessage")).to_contain_text("建立活動資料備份")
    confirm_again(page)
    expect(page.locator("#backupReady")).not_to_have_attribute("data-job-id", earlier["id"] if earlier else "", timeout=60_000)
    expect(page.locator("#backupReadyText")).to_contain_text("活動資料備份已建立", timeout=60_000)
    _no_sideways_scroll(page)

    def download():
        page.click("#backupDownloadBtn")
        expect(page.locator("#confirmMessage")).to_contain_text("驗證一次只能下載一次")
        with page.expect_download(timeout=60_000) as started:
            confirm_again(page)
        return started.value

    download().cancel()  # 中斷之後要重新驗證，不必重新建立備份
    done = download()
    assert done.failure() is None
    done.save_as(tmp_path / "b.pbbak")
    assert (tmp_path / "b.pbbak").stat().st_size == page.request.get("/api/admin/backup/status").json()["job"]["size"]
    assert steps == ["授權", "下載", "授權", "下載"]


def test_new_messages_in_english(new_page):
    page = new_page(viewport=PHONE)
    page.add_init_script("location.protocol === 'http:' && localStorage.setItem('pb-lang', 'en')")
    log_in(page)
    _open(page, "backup")
    card = page.locator("#backupCard")
    for text in ("Event data backup", "Full system backup", "Treat either file as sensitive"):
        expect(card).to_contain_text(text)
    assert not CHINESE.search(card.inner_text())
    _no_sideways_scroll(page)
    page.locator("label:has(#backupIncludeSensitive)").click()
    page.click("#backupCreateBtn")
    expect(page.locator("#confirmMessage")).to_contain_text("Create a full system backup")
    page.click("#confirmCancelBtn")
    _open(page, "content")
    page.locator("label:has(#galleryEnabled)").click()
    page.click("#saveGalleryBtn")
    expect(page.locator("#confirmMessage")).to_contain_text("Turn on the public gallery?")
    assert not CHINESE.search(page.locator("#confirmModal").inner_text())
    page.click("#confirmCancelBtn")
    page.locator("label:has(#galleryEnabled)").click()  # 離開前恢復原狀
