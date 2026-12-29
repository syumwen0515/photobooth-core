"""取件錯誤頁、後台未儲存內容的保留，以及重置前列出還原時留下的舊資料。"""

import re

from playwright.sync_api import expect

from conftest import confirm_again, log_in


def _open_admin(page, page_id: str) -> None:
    """重新載入後台：只換 # 不會重新讀取資料，測試設定的假回應就用不到。"""
    page.goto("about:blank")
    page.goto(f"/admin#{page_id}", wait_until="domcontentloaded")
    page.wait_for_selector(f"#page-{page_id}:visible .wa-card:visible")


def test_wrong_pickup_link_lets_guest_retype_the_code(new_page):
    page = new_page(viewport={"width": 390, "height": 844})
    assert page.goto("/download/ZZZZZZ", wait_until="domcontentloaded").status == 404
    expect(page.locator("#pk-msg")).to_contain_text("請確認取件碼後重新輸入")
    page.fill("#pk-code", "YYYYYY")
    expect(page.locator("#pk-msg")).to_have_text("")
    page.click("#pk-submit")
    expect(page.locator("#pk-msg")).to_contain_text("找不到照片，可能是輸入錯誤、已過期或已停用")


def test_pickup_page_tells_busy_from_too_many_wrong_codes(new_page):
    page = new_page(viewport={"width": 390, "height": 844})
    page.goto("/pickup", wait_until="domcontentloaded")
    for reason, retry, text in (("wrong-codes", "840", "輸入錯誤太多次，請 14 分鐘後再試"), ("busy", "60", "目前使用人數較多")):
        page.route("**/api/pickup", lambda route, _request, reason=reason, retry=retry: route.fulfill(
            status=429, headers={"X-Limit-Reason": reason, "Retry-After": retry}, json={"detail": ""}))
        page.fill("#pk-code", "ABCDEF")
        page.click("#pk-submit")
        expect(page.locator("#pk-msg")).to_contain_text(text)
        page.unroute("**/api/pickup")


def test_pickup_page_accepts_eight_character_codes(new_page):
    """歷史紀錄不完整時發 8 碼：說明要寫到，輸入後也照樣送出。"""
    page = new_page(viewport={"width": 390, "height": 844})
    sent = []
    page.route("**/api/pickup", lambda route, request: (sent.append(request.post_data_json), route.fulfill(status=404, json={"detail": ""})))
    page.goto("/pickup", wait_until="domcontentloaded")
    expect(page.locator(".pk-desc")).to_contain_text("6 或 8 碼")
    page.fill("#pk-code", "ABC")
    page.click("#pk-submit")
    expect(page.locator("#pk-msg")).to_contain_text("6 或 8 碼")
    page.fill("#pk-code", "abcdefgh")
    page.click("#pk-submit")
    expect(page.locator("#pk-msg")).to_contain_text("找不到照片")
    assert sent == [{"code": "ABCDEFGH"}]


def test_font_list_refresh_keeps_the_unsaved_home_font(admin_page):
    page = admin_page
    fonts = ["MyA"]
    page.route("**/api/fonts", lambda route: route.fulfill(json={"fonts": [
        {"family": name, "filename": f"{name}.ttf", "format": "truetype"} for name in fonts]}))
    page.route("**/api/admin/fonts", lambda route: (fonts.append("MyB"), route.fulfill(json={"uploaded": [{}], "errors": []})))
    _open_admin(page, "content")
    expect(page.locator('#idxFont option[value="MyA"]')).to_have_count(1)
    expect(page.locator("#idxMainTitle")).not_to_have_value("")  # 已儲存的首頁文字也載入完才開始改
    page.select_option("#idxFont", "MyA")
    page.set_input_files("#fontFile", {"name": "MyB.ttf", "mimeType": "font/ttf", "buffer": b"x"})
    expect(page.locator('#idxFont option[value="MyB"]')).to_have_count(1)
    expect(page.locator("#idxFont")).to_have_value("MyA")
    page.locator("#langLabel").click()
    expect(page.locator("#langLabel")).to_have_text("中")
    expect(page.locator("#idxFont")).to_have_value("MyA")
    fonts.remove("MyA")
    page.route("**/api/admin/fonts/*", lambda route: route.fulfill(json={}))
    page.locator("#customFontList .font-delete-btn").first.dispatch_event("click")
    page.click("#confirmAcceptBtn")
    expect(page.locator('#idxFont option[value="MyA"]')).to_have_count(0)
    expect(page.locator("#idxFont")).not_to_have_value("")


def test_restoring_one_access_setting_keeps_other_unsaved_text(admin_page):
    page = admin_page
    _open_admin(page, "access")
    suffixes, paths = page.locator("#access-scan_nested_sensitive_suffixes"), page.locator("#access-scan_sensitive_paths")
    suffixes.fill("/.env\n/custom.bak")
    page.click("#saveAccessSettingsBtn")
    confirm_again(page)
    reset = page.locator('[data-reset-key="scan_nested_sensitive_suffixes"]')
    expect(reset).to_be_visible()
    paths.fill("/still-typing")
    reset.click()
    if page.locator("#confirmAcceptBtn").is_visible():
        page.click("#confirmAcceptBtn")
    expect(reset).to_have_count(0)
    expect(paths).to_have_value("/still-typing")
    expect(suffixes).to_have_value(re.compile("/.git/config"))
    page.locator("#langLabel").click()
    expect(page.locator("#page-access .sys-group-title").first).to_have_text(re.compile("[A-Za-z]"))
    expect(paths).to_have_value("/still-typing")


def test_reset_dialog_lists_kept_copies_and_shows_what_remains(new_page):
    page = new_page(viewport={"width": 390, "height": 844})
    log_in(page)
    copies = [{"name": f".storage-pre-restore-{n}", "modified_at": 1766600000 + n, "file_count": 12, "total_bytes": 5_000_000}
              for n in range(2)]
    sent = []
    page.route("**/api/admin/restore/previous", lambda route: route.fulfill(json={"entries": copies}))
    page.route("**/api/admin/reset", lambda route: (sent.append(route.request.post_data_json), route.fulfill(json={
        "ok": False, "message": "系統重置未完成", "failed": ["incoming_photos"],
        "details": {"incoming_photos": "失敗: 已刪除 3 個，還有 1 個刪不掉：a.jpg"}, "remaining_previous": copies[:1]})))
    _open_admin(page, "reset")
    page.click("#resetBtn")
    expect(page.locator("#confirmExtra li")).to_have_count(2)
    page.check("#resetDeleteKept")
    page.fill("#confirmPassword", "secret")
    page.fill("#confirmCode", "123456")
    page.click("#confirmAcceptBtn")
    result = page.locator("#resetResult")
    expect(result).to_contain_text("照片與取件碼：失敗: 已刪除 3 個")
    expect(result).to_contain_text("還留著 1 份還原前的舊資料")
    assert sent == [{"password": "secret", "code": "123456", "delete_previous": [copy["name"] for copy in copies]}]
    result.locator(".ov-link").click()
    expect(page.locator("#page-backup")).to_be_visible()


def test_overview_explains_unusable_camera_files(admin_page):
    page = admin_page
    page.route("**/api/admin/incoming?*", lambda route: route.fulfill(json={
        "photos": [], "count": 0, "total": 0, "page": 1, "page_size": 24, "pages": 1,
        "unsupported": {"count": 2, "files": [
            {"filename": "IMG_1.HEIC", "reason": "heic"}, {"filename": "IMG_2.HEIC", "reason": "heic"}]}}))
    _open_admin(page, "overview")
    expect(page.locator("#ovAttention")).to_contain_text("IMG_1.HEIC、IMG_2.HEIC（HEIC 格式")
