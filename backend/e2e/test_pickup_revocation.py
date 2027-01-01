"""照片頁的停用與補發：確認視窗、狀態標籤、公開相簿、批次、子帳號看到的按鈕，以及沒有收到回應時的處理。"""

import pytest
from playwright.sync_api import expect

from conftest import ADMINS, api_log_in, confirm_again, photo_file, run_server

STAFF_PASSWORD = "staff-e2e-password-1"
REISSUE, REVOKE = "**/api/admin/pickup/reissue", "**/api/admin/pickup/revoke"


@pytest.fixture(scope="module")
def host(tmp_path_factory):
    with run_server(tmp_path_factory.mktemp("revocation")) as url:
        yield ADMINS[url]


@pytest.fixture
def desk(browser, host):
    """開好的照片頁；upload(顏色) 上傳一張，card(照片) 是它的卡片。"""
    contexts, problems = [], []

    def create(width=1280, language="zh-TW", colors=("teal",)):
        context = browser.new_context(base_url=host.url, locale=language, viewport={"width": width, "height": 900})
        context.set_default_timeout(15_000)
        contexts.append(context)
        page = context.new_page()
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.on("console", lambda message: problems.append(message.text)
                if message.type == "error" and "Failed to load resource" not in message.text else None)
        headers = api_log_in(page.request, host.url)
        page.photos = []
        for color in colors:
            response = page.request.post("/api/admin/upload-incoming", multipart={"file": photo_file(color)}, headers=headers)
            assert response.ok, response.text()
            page.photos.append(response.json())
        page.goto("/admin#photos", wait_until="domcontentloaded")
        page.wait_for_selector("#page-photos:visible .inc-card")
        if language == "en":
            page.click("#langToggle")
        return page

    yield create
    for context in contexts:
        context.close()
    assert not problems, problems


def _card(page, index=0):
    return page.locator(f'.inc-card[data-filename="{page.photos[index]["filename"]}"]')


def _listed(page, index=0):
    photos = page.request.get("/api/admin/incoming?page_size=96").json()["photos"]
    return next(photo for photo in photos if photo["filename"] == page.photos[index]["filename"])


def _guest(page, code):
    return page.request.get(f"/api/photo/{code}").status


def test_reissue_then_revoke_then_reopen_with_a_new_code(desk):
    page = desk()
    card, old = _card(page), page.photos[0]["code"]
    expect(card.locator(".inc-pickup-active")).to_have_text("可以取件")
    card.get_by_role("button", name="補發").click()
    expect(page.locator("#confirmMessage")).to_contain_text("立刻永久失效")
    page.click("#confirmCancelBtn")
    assert _guest(page, old) == 200
    card.get_by_role("button", name="補發").click()
    page.click("#confirmAcceptBtn")
    confirm_again(page)  # 這個登入第一次補發：驗證一次，10 分鐘內不再詢問
    expect(page.locator("#toast")).to_contain_text("新的取件碼是")
    new = _listed(page)["code"]
    expect(card.locator(".inc-code span").last).to_have_text(new)
    assert new != old and _guest(page, old) == 404 and _guest(page, new) == 200

    card.get_by_role("button", name="停用取件").click()
    expect(page.locator("#confirmExtra")).to_contain_text("不能恢復")
    expect(page.locator("#confirmExtra")).to_contain_text("照片檔案不會刪除")
    expect(page.locator("#revokeHideGallery")).to_be_checked()
    page.click("#confirmAcceptBtn")
    expect(card.locator(".inc-pickup-note")).to_contain_text("取件已停用")
    expect(card.locator(".inc-hidden-badge")).to_be_visible()
    expect(card.get_by_role("button", name="停用取件")).to_have_count(0)
    assert _guest(page, new) == 404

    card.get_by_role("button", name="補發").click()
    expect(page.locator("#confirmMessage")).to_contain_text("重新開放取件")
    confirm_again(page)  # 已停用的每次都要驗證
    expect(card.locator(".inc-pickup-active")).to_be_visible()
    listed = _listed(page)
    assert listed["gallery_hidden"] is True and _guest(page, listed["code"]) == 200 and _guest(page, new) == 404


def test_gallery_choice_can_be_turned_off(desk):
    page = desk(colors=("navy",))
    card = _card(page)
    card.get_by_role("button", name="停用取件").click()
    page.uncheck("#revokeHideGallery")
    page.click("#confirmAcceptBtn")
    expect(card.locator(".inc-pickup-note")).to_contain_text("取件已停用")
    expect(card.locator(".inc-hidden-badge")).to_be_hidden()
    assert _listed(page)["gallery_hidden"] is False


def test_batch_shows_how_many_are_affected(desk):
    page = desk(colors=("red", "green", "blue"))
    _card(page, 2).get_by_role("button", name="停用取件").click()
    page.click("#confirmAcceptBtn")
    expect(_card(page, 2).locator(".inc-pickup-note")).to_be_visible()
    page.click("#incomingSelectBtn")
    button = page.locator("#incomingRevokePickedBtn")
    expect(button).to_be_disabled()
    for index in range(3):
        _card(page, index).locator(".inc-thumb-wrap").click()
    expect(button).to_have_text("停用 2 張取件")
    page.fill("#incomingSearch", page.photos[0]["filename"])  # 其他兩張不在畫面上，選取仍然保留
    expect(page.locator(".inc-card")).to_have_count(1)
    button.click()
    message = page.locator("#confirmMessage")
    expect(message).to_contain_text("停用選取的 2 張照片的取件")
    expect(message).to_contain_text("另外選取的 1 張已經停用")
    expect(message).to_contain_text("其中 1 張不在目前的畫面上")
    confirm_again(page)
    expect(page.locator("#toast")).to_contain_text("已停用 2 張照片的取件")
    expect(page.locator("#incomingSelectBar")).to_be_hidden()
    assert [_listed(page, index)["pickup"] for index in range(3)] == ["revoked"] * 3
    assert all(_guest(page, photo["code"]) == 404 for photo in page.photos)


def test_batch_that_changed_meanwhile_stops_nothing(desk):
    page = desk(colors=("olive", "gold"))
    page.click("#incomingSelectBtn")
    for index in range(2):
        _card(page, index).locator(".inc-thumb-wrap").click()
    page.route("**/api/admin/pickup/revoke-selected", lambda route: route.fulfill(
        status=409, json={"detail": "照片的取件狀態已經和畫面上不同，沒有停用任何取件。請重新整理後再試一次"}))
    page.click("#incomingRevokePickedBtn")
    confirm_again(page)
    expect(page.locator("#toastErrors")).to_contain_text("沒有停用任何取件")
    expect(page.locator("#incomingSelectBar")).to_be_hidden()  # 重新看過現在的狀態再選
    assert all(_guest(page, photo["code"]) == 200 for photo in page.photos)


def test_answer_that_never_arrives_is_not_shown_as_success(desk):
    """伺服器已經補發，瀏覽器沒有收到：重新讀取照片，畫面上就是目前的取件碼。"""
    page = desk(colors=("purple",))
    card, old = _card(page), page.photos[0]["code"]
    card.get_by_role("button", name="補發").click()
    page.click("#confirmAcceptBtn")
    page.wait_for_selector("#confirmCode:visible")

    def lose(route):
        route.fetch()
        route.abort()

    page.route(REISSUE, lose)
    confirm_again(page)
    expect(page.locator("#toastErrors")).to_contain_text("不確定有沒有完成")
    new = _listed(page)["code"]
    assert new != old
    expect(card.locator(".inc-code span").last).to_have_text(new)


def test_revocation_that_was_not_saved_is_shown_as_an_error(desk):
    page = desk(colors=("pink",))
    page.route(REVOKE, lambda route: route.fulfill(
        status=500, json={"detail": "已經停用取件，但無法保存（No space left on device）；重新啟動後可能恢復"}))
    _card(page).get_by_role("button", name="停用取件").click()
    page.click("#confirmAcceptBtn")
    expect(page.locator("#toastErrors")).to_contain_text("無法保存")
    expect(page.locator("#toast")).to_be_hidden()


def test_sub_account_only_gets_the_single_revocation(desk, browser, host):
    page = desk(colors=("brown",))
    token = page.request.get("/api/auth/csrf").json()["token"]
    proof = {"password": "e2e-only-password-1", "code": host.totp()}
    assert page.request.post("/api/admin/step-up", data={"scope": "accounts", **proof}, headers={"X-CSRF-Token": token}).ok
    made = page.request.post("/api/admin/accounts", data={"username": "desk", "password": STAFF_PASSWORD}, headers={"X-CSRF-Token": token})
    assert made.ok, made.text()
    context = browser.new_context(base_url=host.url, locale="zh-TW", viewport={"width": 390, "height": 844})
    staff = context.new_page()
    staff.goto("/login", wait_until="domcontentloaded")
    staff.fill("#username", "desk")
    staff.fill("#password", STAFF_PASSWORD)
    staff.click("#loginBtn")
    staff.wait_for_url("**/admin*", wait_until="domcontentloaded")
    staff.goto("about:blank")
    staff.goto("/admin#photos", wait_until="domcontentloaded")
    staff.photos = page.photos
    card = _card(staff)
    revoke = card.get_by_role("button", name="停用取件")
    expect(revoke).to_be_visible()
    expect(staff.locator("#sidebarUser")).to_contain_text("desk")
    expect(staff.locator('[data-pickup="reissue"]:visible')).to_have_count(0)
    staff.click("#incomingSelectBtn")
    card.locator(".inc-thumb-wrap").click()
    expect(staff.locator("#incomingRevokePickedBtn")).to_be_hidden()
    staff.click("#incomingPickDoneBtn")
    revoke.click()
    staff.click("#confirmAcceptBtn")
    expect(card.locator(".inc-pickup-note")).to_contain_text("取件已停用")
    assert _guest(page, page.photos[0]["code"]) == 404
    context.close()


@pytest.mark.parametrize("language", ["zh-TW", "en"])
@pytest.mark.parametrize("width", [360, 1280])
def test_cards_and_dialogs_fit_and_are_translated(desk, language, width):
    page = desk(width, language, colors=("white", "black"))
    card = _card(page)
    expect(card.locator(".inc-pickup-active")).to_have_text("Pickup available" if language == "en" else "可以取件")
    page.wait_for_timeout(500)  # 進場動畫結束後再量
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    buttons = card.locator(".photo-actions button:visible")
    expect(buttons).to_have_count(6)
    for box in buttons.evaluate_all("items => items.map(b => ({text: b.textContent, over: b.scrollWidth - b.clientWidth, height: b.getBoundingClientRect().height}))"):
        assert box["over"] <= 1 and box["height"] >= (43.9 if width < 760 else 31.9), box
    card.locator('[data-pickup="revoke"]').click()
    dialog = page.locator("#confirmModal .confirm-dialog")
    text = dialog.inner_text()
    assert ("cannot be restored" if language == "en" else "不能恢復") in text
    for wrong in ("confirm.", "pickup.", "{0}", "undefined"):
        assert wrong not in text
    box = dialog.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width and box["height"] <= 900
    page.click("#confirmCancelBtn")
    card.locator('[data-pickup="reissue"]').click()
    assert "{0}" not in dialog.inner_text() and "confirm." not in dialog.inner_text()
    page.click("#confirmCancelBtn")
    page.click("#incomingSelectBtn")
    card.locator(".inc-thumb-wrap").click()
    expect(page.locator("#incomingRevokePickedBtn")).to_have_text("Disable codes (1)" if language == "en" else "停用 1 張取件")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
