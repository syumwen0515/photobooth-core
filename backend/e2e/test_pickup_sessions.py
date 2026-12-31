"""取件場次頁與照片卡片：建立前看到的說明、延長與縮短、整場停用、改正場次、沒有預設值的期限選擇、子帳號與手機寬度。"""

import json
import time

import pytest
from playwright.sync_api import expect

from conftest import ADMINS, api_log_in, confirm_again, photo_file, run_server
from test_pickup_revocation import STAFF_PASSWORD, _card, _guest, _listed, desk  # noqa: F401 — desk 由 pytest 依名稱取用

HOUR = 3600


@pytest.fixture(scope="module")
def host(tmp_path_factory):
    with run_server(tmp_path_factory.mktemp("sessions")) as url:
        yield ADMINS[url]


def _open(page):
    page.goto("/admin#sessions", wait_until="domcontentloaded")
    page.wait_for_selector("#sessionsIntakeRows .ov-row")


def _local(page, seconds):
    return page.evaluate("s => { const d = new Date(s * 1000); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); }", seconds)


def _create(page, name, hours=3, grace="24"):
    page.fill("#sessionsName", name)
    page.fill("#sessionsEnd", _local(page, time.time() + hours * HOUR))
    page.select_option("#sessionsGrace", grace)
    page.click("#sessionsCreateBtn")


def _row(page, name):
    return page.locator("#sessionsRows .ov-row", has_text=name)


def _upload(page, color):
    token = page.request.get("/api/auth/csrf").json()["token"]
    response = page.request.post("/api/admin/upload-incoming", multipart={"file": photo_file(color)}, headers={"X-CSRF-Token": token})
    assert response.ok, response.text()
    page.photos.append(response.json())
    return response.json()


def test_a_session_from_creation_to_revocation(desk):  # noqa: F811
    page = desk()
    _open(page)
    expect(page.locator("#sessionsIntakeRows")).to_contain_text("不限期限")
    expect(page.locator("#sessionsIntakeRows")).to_contain_text("相機、FTP 與後製軟體裡還沒送達的照片無法得知")
    _create(page, "婚禮 $& 上半場")
    message = page.locator("#confirmMessage")
    for text in ("目前：新照片不限期限", "還在處理：0 張", "後製軟體", "取件到"):
        expect(message).to_contain_text(text)
    page.click("#confirmAcceptBtn")
    row = _row(page, "婚禮 $& 上半場")
    expect(row).to_contain_text("進行中")
    expect(row).to_contain_text("寬限期 24 小時")
    photo = _upload(page, "navy")
    assert _guest(page, photo["code"]) == 200

    # 延長：第一次詢問，10 分鐘內不再詢問
    until = _listed(page, 1)["pickup_until"]
    for hours, asks in ((5, True), (6, False)):
        row.get_by_role("button", name="調整時間").click()
        page.fill("#sessionChangeEnd", _local(page, time.time() + hours * HOUR))
        page.click("#confirmAcceptBtn")
        if asks:
            confirm_again(page)
        expect(page.locator("#toast")).to_contain_text("已調整")
        expect(row).to_contain_text(page.evaluate("h => new Date(Date.now() + h * 3600000).getHours().toString().padStart(2, '0') + ':'", hours))
        assert _listed(page, 1)["pickup_until"] > until
        until = _listed(page, 1)["pickup_until"]

    # 縮短到會立刻過期：先看到張數，取消就不執行
    row.get_by_role("button", name="調整時間").click()
    page.select_option("#sessionChangeGrace", "0")
    page.click("#confirmAcceptBtn")
    expect(row).to_contain_text("寬限期 0 小時")
    row.get_by_role("button", name="現在結束").click()
    page.click("#confirmAcceptBtn")
    expect(message).to_contain_text("1 張照片會立刻過期")
    page.click("#confirmCancelBtn")
    assert _guest(page, photo["code"]) == 200

    row.get_by_role("button", name="調整時間").click()
    page.select_option("#sessionChangeGrace", "custom")
    page.fill("#sessionChangeCustom", "2")
    page.click("#confirmAcceptBtn")  # 剛才驗證過延長，還在 10 分鐘內
    expect(row).to_contain_text("寬限期 2 小時")
    row.get_by_role("button", name="現在結束").click()
    expect(message).to_contain_text("後製軟體")
    page.click("#confirmAcceptBtn")
    expect(row).to_contain_text("仍可取件")
    assert _guest(page, photo["code"]) == 200

    row.get_by_role("button", name="整場停用").click()
    expect(message).to_contain_text("執行前才收到的也包含在內")
    expect(message).to_contain_text("永久失效")
    confirm_again(page)
    expect(row).to_contain_text("整場已停用")
    expect(row.get_by_role("button")).to_have_count(0)
    assert _guest(page, photo["code"]) == 404 and _guest(page, page.photos[0]["code"]) == 200

    page.get_by_role("button", name="改為不限期限").click()
    confirm_again(page)
    expect(page.locator("#sessionsIntakeRows")).to_contain_text("新照片不限期限")


def test_names_over_the_limit_are_kept_and_explained(desk):  # noqa: F811
    """貼上太長的名稱時不截斷：說明超過幾個字，改短之前不能建立。"""
    page = desk()
    _open(page)
    page.fill("#sessionsName", "場" * 61)
    expect(page.locator("#sessionsNameCount")).to_contain_text("61")
    expect(page.locator("#sessionsCreateBtn")).to_be_disabled()
    assert page.input_value("#sessionsName") == "場" * 61
    page.fill("#sessionsName", "場" * 60)
    expect(page.locator("#sessionsNameCount")).to_have_text("60/60")
    expect(page.locator("#sessionsCreateBtn")).to_be_enabled()


def test_correcting_the_session_of_a_late_photo(desk):  # noqa: F811
    page = desk()
    _open(page)
    _create(page, "第一場")
    page.click("#confirmAcceptBtn")
    expect(_row(page, "第一場")).to_contain_text("進行中")
    _create(page, "第二場", hours=8)
    expect(page.locator("#confirmMessage")).to_contain_text("目前：新照片歸到「第一場」")
    page.click("#confirmAcceptBtn")
    expect(_row(page, "第二場")).to_contain_text("新照片歸到這裡")
    photo = _upload(page, "olive")
    page.goto("/admin#photos", wait_until="domcontentloaded")
    card = _card(page, 1)
    expect(card.locator(".inc-terms")).to_contain_text("第二場")
    expect(card.locator(".inc-terms")).to_contain_text("收到")
    card.get_by_role("button", name="場次與期限").click()
    page.click("#confirmAcceptBtn")
    expect(page.locator("#confirmModal")).to_be_visible()  # 沒有選擇就不能繼續
    page.select_option("#termsTarget", label=page.locator("#termsTarget option", has_text="第一場").inner_text())
    page.click("#confirmAcceptBtn")  # 期限比較短：不必再次驗證
    expect(card.locator(".inc-terms")).to_contain_text("第一場")
    card.get_by_role("button", name="場次與期限").click()
    page.select_option("#termsTarget", "unlimited")
    page.click("#confirmAcceptBtn")
    expect(page.locator("#confirmMessage")).to_contain_text("放寬期限")  # 比較寬：每次驗證
    confirm_again(page)
    expect(card.locator(".inc-terms")).to_contain_text("不限期限")
    assert _guest(page, photo["code"]) == 200


def test_terms_have_no_default_when_the_records_were_lost(browser, tmp_path):
    with run_server(tmp_path / "lost") as url:
        host = ADMINS[url]
        context = browser.new_context(base_url=url, locale="zh-TW", viewport={"width": 1280, "height": 900})
        page = context.new_page()
        headers = api_log_in(page.request, url)
        photo = page.request.post("/api/admin/upload-incoming", multipart={"file": photo_file()}, headers=headers).json()
        created = page.request.post("/api/admin/pickup/sessions", headers=headers, data={
            "name": "第一場", "ends_at": int(time.time()) + HOUR, "grace_hours": 0, "request_id": "0" * 32,
            "intake": page.request.get("/api/admin/pickup/sessions").json()["intake"]["version"]})
        assert created.ok, created.text()
        host.close()
        for path in host.root.rglob("pickup_access.json"):
            path.unlink()
        host.start()
        api_log_in(page.request, url)
        page.goto("/admin#photos", wait_until="domcontentloaded")
        page.locator("#pickupRows").get_by_role("button", name="開放 1 張取件").click()
        choices = page.locator("#confirmExtra input[type=radio]")
        expect(choices).to_have_count(2)
        assert [choice.is_checked() for choice in choices.all()] == [False, False]
        page.fill("#confirmPassword", "x")
        page.fill("#confirmCode", "000000")
        page.click("#confirmAcceptBtn")
        expect(page.locator("#confirmModal")).to_be_visible()
        assert _guest(page, photo["code"]) == 404
        page.locator("#confirmExtra").get_by_text("指定取件期限").click()
        page.fill("#termsUntil", _local(page, time.time() + 2 * HOUR))
        confirm_again(page)
        expect(page.locator("#toast")).to_contain_text("已開放 1 張")
        assert _guest(page, photo["code"]) == 200 and page.request.get("/api/admin/incoming").json()["photos"][0]["pickup_until"]
        context.close()


def test_staff_can_look_but_not_change(desk, browser, host):  # noqa: F811
    admin = desk()
    token = admin.request.get("/api/auth/csrf").json()["token"]
    scope = admin.request.post("/api/admin/step-up", headers={"X-CSRF-Token": token},
                               data={"scope": "accounts", "password": "e2e-only-password-1", "code": host.totp()})
    assert scope.ok, scope.text()
    assert admin.request.post("/api/admin/accounts", headers={"X-CSRF-Token": token}, data={"username": "helper", "password": STAFF_PASSWORD}).ok
    context = browser.new_context(base_url=host.url, locale="zh-TW")
    page = context.new_page()
    token = page.request.get("/api/auth/csrf").json()["token"]
    assert page.request.post("/api/auth/login", headers={"X-CSRF-Token": token}, data={"username": "helper", "password": STAFF_PASSWORD}).ok
    _open(page)
    expect(page.locator("#sessionsIntakeRows")).to_contain_text("只有 admin")
    expect(page.locator("#sessionsCreateCard")).to_be_hidden()
    expect(page.locator("#page-sessions button:visible")).to_have_count(0)
    page.goto("/admin#photos", wait_until="domcontentloaded")
    page.wait_for_selector(".inc-card")
    expect(page.locator('[data-pickup="terms"]:visible')).to_have_count(0)
    context.close()


@pytest.mark.parametrize("language", ["zh-TW", "en"])
def test_phone_width_fits_and_buttons_are_large_enough(desk, language):  # noqa: F811
    page = desk(width=360, language=language)
    page.route("**/api/admin/pickup/sessions", lambda route: _with_problem(route))
    _open(page)
    page.wait_for_timeout(500)  # 進場動畫
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    small = page.evaluate("""[...document.querySelectorAll('#page-sessions button, #page-sessions input, #page-sessions select')]
        .filter(el => el.offsetParent && el.getBoundingClientRect().height < 43.9).map(el => el.textContent || el.id)""")
    assert not small, small
    expect(page.locator('#sessionsIntakeRows [data-pickup="clock"]')).to_be_visible()


def _with_problem(route):
    """同一份內容加上主機時間異常與很長的場次名稱。"""
    response = route.fetch()
    body = response.json()
    now = int(time.time())
    body["clock"] = {"problem": "behind", "expiring": 3}
    body["sessions"] = [{
        "id": "0" * 16, "name": "很長的場次名稱" * 8, "starts_at": now, "ends_at": now + HOUR, "grace": 86400, "until": now + 90000, "version": 1,
        "state": "clock", "receiving": True,
        "counts": dict.fromkeys(("total", "active", "expired", "held", "revoked", "missing", "clock", "own_limit", "late"), 12345),
    }]
    route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
