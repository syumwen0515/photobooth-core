"""取件授權的畫面：總覽提醒、照片頁的確認、照片卡片，以及客人看到的說明。真的服務、真的檔案。"""

import json
import os

import pytest
from playwright.sync_api import expect

from conftest import ADMINS, api_log_in, confirm_again, photo_file, run_server

STATUS = "**/api/admin/pickup/status"
QUIET = {
    "problem": None, "unsaved": False, "unconfirmed": False, "intake": "unlimited", "held": 0, "openable": 0, "without_code": 0, "without_reissue": 0, "interrupted": 0, "reasons": {},
    "held_files": [], "changed": 0, "changed_files": [], "unhashed": 0, "history_complete": True, "history_ratio": 0.0,
    "history_warning": False, "history_full": False, "history_count": 0,
    "upgrade": None, "change_time": True,
}
EVERYTHING = {
    **QUIET, "unsaved": True, "intake": "unknown", "upgrade": {"count": 7, "token": "0" * 32}, "change_time": False, "held": 19, "openable": 10, "without_code": 2, "without_reissue": 1, "interrupted": 1,
    "reasons": {"restored": 9, "guard-lost": 3, "upgrade": 7}, "changed": 1, "history_complete": False, "history_ratio": 0.85, "history_warning": True, "history_count": 170000,
    "changed_files": [{"filename": "1700000000000_a-very-long-camera-file-name-that-has-to-wrap-somewhere.jpg", "at": 1700000000,
                       "verified": False, "revision": "1-1-1", "state": "active"}],
}


@pytest.fixture(scope="module")
def host(tmp_path_factory):
    """自己的服務：要停止服務、弄丟檔案再啟動。"""
    with run_server(tmp_path_factory.mktemp("pickup")) as url:
        yield ADMINS[url]


def _restart(admin) -> None:
    admin.close()
    admin.start()


def _upload(page, headers, color):
    response = page.request.post("/api/admin/upload-incoming", multipart={"file": photo_file(color)}, headers=headers)
    assert response.ok, response.text()
    return response.json()


def _status(page):
    return page.request.get("/api/admin/pickup/status").json()


def test_admin_reopens_after_the_records_were_lost(browser, host):
    context = browser.new_context(base_url=host.url, locale="zh-TW", viewport={"width": 1280, "height": 900})
    page = context.new_page()
    headers = api_log_in(page.request, host.url)
    photos = [_upload(page, headers, color) for color in ("teal", "red")]
    guest = browser.new_context(base_url=host.url, locale="zh-TW").new_page()
    guest.goto(f"/download/{photos[0]['code']}", wait_until="domcontentloaded")
    expect(guest.locator("#pk-form")).to_have_count(0)

    host.close()
    (host.root / "storage" / "pickup_access.json").unlink()
    host.start()
    guest.goto(f"/download/{photos[0]['code']}", wait_until="domcontentloaded")
    expect(guest.locator("#pk-msg")).to_have_text("找不到照片，可能是輸入錯誤、已過期或已停用。請確認取件碼後重新輸入，或洽主辦單位")

    api_log_in(page.request, host.url)
    page.goto("/admin#photos", wait_until="domcontentloaded")
    card = page.locator("#pickupCard")
    expect(card).to_contain_text("2 張照片暫停取件")
    expect(page.locator(".inc-pickup-note")).to_have_count(2)
    first = page.locator(f'.inc-card[data-filename="{photos[0]["filename"]}"]')
    first.get_by_role("button", name="開放取件").click()
    page.locator("#confirmCancelBtn").click()
    assert _status(page)["held"] == 2  # 取消不改變任何東西
    first.get_by_role("button", name="開放取件").click()
    confirm_again(page)
    expect(card).to_contain_text("1 張照片暫停取件")
    page.get_by_role("button", name="開放 1 張取件").click()
    confirm_again(page)
    expect(card).to_be_hidden()
    expect(page.locator(".inc-pickup-note")).to_have_count(0)
    guest.goto(f"/download/{photos[1]['code']}", wait_until="domcontentloaded")
    expect(guest.locator("#pk-form")).to_have_count(0)
    context.close()
    guest.context.close()


def test_admin_confirms_the_first_upgrade_once(browser, host):
    """只剩照片與舊格式的 photo_codes.json：登入與收件照常，admin 確認一次後，原本的取件碼照舊使用。"""
    context = browser.new_context(base_url=host.url, locale="zh-TW", viewport={"width": 390, "height": 844})
    page = context.new_page()
    old = _upload(page, api_log_in(page.request, host.url), "olive")
    host.close()
    storage = host.root / "storage"
    codes = json.loads((storage / "photo_codes.json").read_text(encoding="utf-8"))
    (storage / "photo_codes.json").write_text(json.dumps(codes), encoding="utf-8")
    for path in (storage / "pickup_access.json", *(host.root / "private").glob("pickup-*.json")):
        path.unlink()
    host.start()
    guest = browser.new_context(base_url=host.url, locale="zh-TW").new_page()
    guest.goto(f"/download/{old['code']}", wait_until="domcontentloaded")
    expect(guest.locator("#pk-msg")).to_be_visible()

    new = _upload(page, api_log_in(page.request, host.url), "gold")
    page.goto("/admin#photos", wait_until="domcontentloaded")
    card = page.locator("#pickupCard")
    expect(card).to_contain_text("可能是第一次升級，也可能是紀錄遺失")
    confirm = card.get_by_role("button", name="確認是第一次升級")
    expect(confirm).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    # 先離開後台頁面：開著的頁面在重新啟動後、重新登入前更新資料會收到 401，自己跳到登入頁，和這裡的載入互相打斷
    page.goto("about:blank")
    _restart(host)  # 重新啟動之後仍在等待
    api_log_in(page.request, host.url)
    assert _status(page)["upgrade"]["count"] == len(codes) + 1
    page.goto("/admin#photos", wait_until="domcontentloaded")
    confirm.click()
    confirm_again(page)  # 沒有選擇期限時不能送出
    assert _status(page)["upgrade"]["count"] == len(codes) + 1
    page.locator('#confirmExtra input[value="unlimited"]').check()
    page.click("#confirmAcceptBtn")
    expect(card).to_be_hidden()
    assert _status(page)["upgrade"] is None and _status(page)["held"] == 0
    for photo in (old, new):
        guest.goto(f"/download/{photo['code']}", wait_until="domcontentloaded")
        expect(guest.locator("#pk-form")).to_have_count(0)
    context.close()
    guest.context.close()


@pytest.mark.parametrize("same", [True, False])
def test_admin_confirms_a_photo_that_was_replaced(browser, host, same):
    context = browser.new_context(base_url=host.url, locale="zh-TW", viewport={"width": 390, "height": 844})
    page = context.new_page()
    headers = api_log_in(page.request, host.url)
    photo = _upload(page, headers, "navy")
    path = host.root / "storage" / "incoming" / photo["filename"]
    path.write_bytes(photo_file("orange")["buffer"])
    os.utime(path, (1_700_000_000, 1_700_000_000))
    page.goto("/admin#overview", wait_until="domcontentloaded")
    for _ in range(80):  # 背景每 30 秒檢查一次
        if _status(page)["changed"]:
            break
        page.wait_for_timeout(500)
    page.reload(wait_until="domcontentloaded")
    row = page.locator("#ovAttention .ov-row", has_text="檔案被其他程式換掉")
    expect(row).to_be_visible()
    row.get_by_role("button").click()
    card = page.locator("#pickupCard")
    expect(card).to_contain_text(photo["filename"])
    card.get_by_role("button", name="查看照片").click()
    expect(page.locator("#photoViewer")).to_be_visible()
    page.keyboard.press("Escape")
    card.get_by_role("button", name="原照片的修正版" if same else "另一張照片").click()
    confirm_again(page)
    expect(card).to_be_hidden()
    assert page.request.get(f"/api/photo/{photo['code']}").status == (200 if same else 404)
    listed = page.request.get("/api/admin/incoming").json()["photos"]
    code = next(entry["code"] for entry in listed if entry["filename"] == photo["filename"])
    assert (code == photo["code"]) is same
    expect(page.locator(f'.inc-card[data-filename="{photo["filename"]}"] .inc-code span').last).to_have_text(code)
    context.close()


@pytest.mark.parametrize("language", ["zh-TW", "en"])
@pytest.mark.parametrize("width", [390, 1280])
def test_every_message_fits_and_is_translated(open_admin, language, width):
    page = open_admin("photos", lambda page: page.route(STATUS, lambda route: route.fulfill(json=EVERYTHING)),
                      viewport={"width": width, "height": 900})
    if language == "en":
        page.click("#langToggle")
    card = page.locator("#pickupCard")
    expect(card).to_contain_text("Reopen 10 pickups" if language == "en" else "開放 10 張取件")
    text = card.inner_text()
    assert "pickup." not in text and "{0}" not in text and "undefined" not in text
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    small = card.evaluate("el => [...el.querySelectorAll('*')].filter(e => e.children.length === 0 && e.textContent.trim()"
                          " && parseFloat(getComputedStyle(e).fontSize) < 13).length")
    assert small == 0
    if width < 760:
        heights = card.evaluate("el => [...el.querySelectorAll('button')].map(b => b.getBoundingClientRect().height)")
        assert min(heights) > 43.9, heights  # 版面計算會有極小的誤差


@pytest.mark.parametrize("language", ["zh-TW", "en"])
def test_unconfirmed_result_is_explained_instead_of_the_general_notice(open_admin, language):
    status = {**QUIET, "unsaved": True, "unconfirmed": True}
    page = open_admin("photos", lambda page: page.route(STATUS, lambda route: route.fulfill(json=status)),
                      viewport={"width": 390, "height": 844})
    if language == "en":
        page.click("#langToggle")
    card = page.locator("#pickupCard")
    expect(card).to_contain_text("is not known" if language == "en" else "無法確認結果")
    expect(card).not_to_contain_text("not saved to disk yet" if language == "en" else "還沒有存到磁碟")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_quiet_when_nothing_needs_attention(open_admin):
    page = open_admin("photos", lambda page: page.route(STATUS, lambda route: route.fulfill(json=QUIET)))
    page.wait_for_load_state("domcontentloaded")
    expect(page.locator("#pickupCard")).to_be_hidden()


def test_guest_sees_a_calm_message_when_the_records_cannot_be_read(browser, host):
    path = host.root / "storage" / "pickup_access.json"
    good = path.read_text(encoding="utf-8")
    host.close()
    path.write_text(json.dumps(json.loads(good) | {"format": 99}), encoding="utf-8")
    try:
        host.start()
        context = browser.new_context(base_url=host.url, locale="zh-TW", viewport={"width": 390, "height": 844})
        page = context.new_page()
        page.goto("/download/ABC234", wait_until="domcontentloaded")
        expect(page.locator("#pk-msg")).to_contain_text("目前暫停取件")
        page.fill("#pk-code", "ABC234")
        page.click("#pk-submit")
        expect(page.locator("#pk-msg")).to_contain_text("目前暫停取件")
        context.close()
        assert json.loads(path.read_text(encoding="utf-8"))["format"] == 99  # 沒有被舊格式蓋掉
    finally:
        host.close()
        path.write_text(good, encoding="utf-8")
        host.start()
