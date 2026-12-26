"""活動當天會用到的主要流程：登入與後台、自拍、網頁取件、平板返回。"""

import io
import re

from PIL import Image
from playwright.sync_api import expect


def _take_selfie(page, retake=False) -> str:
    """選模板、拍三張、送出，回傳取件碼。"""
    page.locator(".tpl-card").first.click()
    for count in range(1, 4):
        page.click("#btn-shoot")
        expect(page.locator(".shot")).to_have_count(count)
    if retake:
        def sources():
            return page.eval_on_selector_all(".shot img", "images => images.map(i => i.src)")

        before = sources()
        page.locator(".shot").nth(1).click()
        page.click("#btn-shoot")
        page.wait_for_selector("#btn-submit:visible")
        after = sources()
        assert [a == b for a, b in zip(after, before)] == [True, False, True]
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")
    code = page.text_content("#result-code").strip()
    assert re.fullmatch(r"[A-Z2-9]{6}", code)
    return code


def test_wrong_password_shows_an_error(new_page):
    page = new_page()
    page.goto("/login", wait_until="domcontentloaded")
    page.fill("#username", "nobody")
    page.fill("#password", "wrong-password")
    page.click("#loginBtn")
    expect(page.locator("#errorMsg")).to_have_text(re.compile(r"\S"))
    assert "/login" in page.url


def test_guest_pages_show_when_external_sites_never_answer(new_page):
    """場地網路擋住 Google 字型時，頁面不能停在空白。"""
    page = new_page(viewport={"width": 390, "height": 844})
    for address in ("/", "/app", "/pickup"):
        page.goto(address, wait_until="domcontentloaded")
        expect(page.locator("body")).to_have_text(re.compile(r"\S"))
        assert page.evaluate("performance.getEntriesByName('first-contentful-paint').length || "
                             "new Promise(done => new PerformanceObserver(() => done(1)).observe({type: 'paint', buffered: true}))")


def test_every_admin_page_opens(admin_page):
    items = admin_page.locator(".nav-item[data-page]")
    page_ids = items.evaluate_all("items => items.map(i => i.dataset.page)")
    assert len(page_ids) >= 17
    # 只有 admin 能用的項目要等權限載入後才會出現
    expect(admin_page.locator(".nav-item[data-page]:visible")).to_have_count(len(page_ids))
    for page_id in page_ids:
        admin_page.click(f".nav-item[data-page={page_id}]")
        admin_page.wait_for_selector(f"#page-{page_id}:visible")
        assert admin_page.locator(".admin-page:visible").count() == 1


def test_admin_pages_fit_a_phone(new_page, admin_page):
    phone = new_page(viewport={"width": 390, "height": 844}, storage_state=admin_page.context.storage_state())
    phone.goto("/admin", wait_until="domcontentloaded")
    phone.wait_for_selector("#page-overview:visible")
    for page_id in phone.eval_on_selector_all("#navSelect option", "options => options.map(o => o.value)"):
        phone.select_option("#navSelect", page_id)
        phone.wait_for_selector(f"#page-{page_id}:visible")
        assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth"), page_id


def test_admin_uploads_and_deletes_a_photo(admin_page):
    buffer = io.BytesIO()
    Image.new("RGB", (800, 600), (90, 120, 150)).save(buffer, "JPEG")
    admin_page.click(".nav-item[data-page=photos]")
    admin_page.set_input_files(
        "#incomingUploadFile", {"name": "e2e-upload.jpg", "mimeType": "image/jpeg", "buffer": buffer.getvalue()})
    card = admin_page.locator(".inc-card[data-filename*='e2e-upload']")
    expect(card).to_have_count(1)
    card.locator("[data-action=delete]").click()
    admin_page.click("#confirmAcceptBtn")
    expect(card).to_have_count(0)


def test_selfie_then_pickup_then_hide_from_gallery(selfie_event, new_page, admin_page):
    guest = new_page(viewport={"width": 390, "height": 844}, permissions=["camera"], accept_downloads=True)
    guest.goto("/app", wait_until="domcontentloaded")
    code = _take_selfie(guest, retake=True)

    guest.goto("/pickup", wait_until="domcontentloaded")
    wrong = "ZZZZZZ" if code != "ZZZZZZ" else "YYYYYY"
    guest.fill("#pk-code", wrong)
    guest.click("#pk-submit")
    expect(guest.locator("#pk-msg")).to_have_text(re.compile(r"\S"))
    guest.fill("#pk-code", code.lower())
    guest.click("#pk-submit")
    guest.wait_for_url(f"**/download/{code}", wait_until="domcontentloaded")
    expect(guest.locator("#photo-img")).not_to_have_js_property("naturalWidth", 0)
    photo = guest.context.request.get(f"/api/photo/{code}")
    with Image.open(io.BytesIO(photo.body())) as image:
        assert image.format == "JPEG" and image.size == (600, 900)

    admin_page.reload(wait_until="domcontentloaded")
    admin_page.click(".nav-item[data-page=photos]")
    card = admin_page.locator(".inc-card", has_text=code)
    card.wait_for()
    filename = card.get_attribute("data-filename")
    request = admin_page.context.request
    assert filename in request.get("/api/gallery").json()["photos"]
    with admin_page.expect_response(re.compile(r"/gallery$")) as saved:
        card.locator("[data-action=gallery]").click()
    assert saved.value.ok
    assert filename not in request.get("/api/gallery").json()["photos"]


def test_shared_tablet_returns_to_start_but_a_phone_does_not(selfie_event, new_page):
    tablet = new_page(viewport={"width": 1024, "height": 768}, permissions=["camera"])
    phone = new_page(viewport={"width": 390, "height": 844}, permissions=["camera"])
    for page, address in ((tablet, "/app?kiosk=1"), (phone, "/app")):
        page.clock.install()
        page.goto(address, wait_until="domcontentloaded")
        _take_selfie(page)
        page.clock.run_for(65_000)
    tablet.wait_for_selector("#view-select:visible")
    assert tablet.text_content("#result-code") == ""
    assert phone.is_visible("#view-result")


def test_roll_snow_into_a_snowman_without_blocking_the_buttons(new_page):
    """聖誕彩蛋：沿著積雪拖動滾出雪球，把小雪球放到大雪球上方讓它掉上去變雪人；
    從太高的地方摔下來的雪球會碎掉；按鈕照常能按。"""
    page = new_page(viewport={"width": 1280, "height": 800})
    page.clock.install(time="2026-12-24T20:00:00")
    page.goto("/", wait_until="domcontentloaded")
    expect(page.locator("#snow-canvas")).to_have_attribute("data-snow", "1")  # 設定載入後才開始下雪
    page.clock.run_for(120_000)  # 讓雪積起來
    canvas = page.locator("#snow-canvas")

    def drag(start, end, steps=30):
        page.mouse.move(*start)
        page.mouse.down()
        for index in range(1, steps + 1):
            page.mouse.move(start[0] + (end[0] - start[0]) * index / steps,
                            start[1] + (end[1] - start[1]) * index / steps)
            page.clock.run_for(16)
        page.clock.run_for(200)      # 停住再放手，不要甩出去
        page.mouse.up()
        page.clock.run_for(1_500)    # 掉落、落定

    drag((150, 795), (650, 795))     # 大雪球停在 x=650
    drag((900, 795), (1100, 795))    # 小雪球停在 x=1100
    expect(canvas).to_have_attribute("data-snowballs", "2")
    expect(canvas).to_have_attribute("data-snowmen", "0")
    drag((1100, 785), (650, 600))    # 拿到大雪球正上方放開，掉上去疊起來
    expect(canvas).to_have_attribute("data-snowmen", "1")

    drag((1165, 795), (1240, 795))   # 第三顆：在還沒被滾過、仍有積雪的地方
    expect(canvas).to_have_attribute("data-snowballs", "3")
    drag((1240, 785), (1240, 60))    # 舉到很高的地方放開：摔碎
    expect(canvas).to_have_attribute("data-snowballs", "2")
    expect(canvas).to_have_attribute("data-snowmen", "1")

    button = page.locator(".btn-ghost").first.bounding_box()
    tag = page.evaluate("([x, y]) => document.elementFromPoint(x, y).tagName",
                        [button["x"] + button["width"] / 2, button["y"] + button["height"] / 2])
    assert tag == "A"


def test_phone_swipe_up_from_the_snow_still_scrolls(new_page):
    """手機：從積雪上往上滑要能捲到下一頁，往旁邊滑才滾雪球。"""
    page = new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    page.clock.install(time="2026-12-24T20:00:00")
    page.goto("/", wait_until="domcontentloaded")
    expect(page.locator("#snow-canvas")).to_have_attribute("data-snow", "1")  # 設定載入後才開始下雪
    page.clock.run_for(90_000)  # 讓雪積起來
    # 預設沒有開相簿，首頁只有一頁；測試時打開第二頁，才有地方可以捲
    page.evaluate("""() => { const g = document.getElementById('gallery-section');
                             g.style.display = 'block'; g.style.minHeight = '100dvh'; }""")
    cdp = page.context.new_cdp_session(page)
    height = page.evaluate("innerHeight")
    canvas = page.locator("#snow-canvas")

    def swipe(x, y, dx, dy, slow=False):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        for index in range(1, 11):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
                {"x": x + dx * index / 10, "y": y + dy * index / 10}]})
            if slow:
                page.clock.run_for(16)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        page.clock.run_for(1_500)

    # 往旁邊滑：滾出雪球，頁面不動
    swipe(160, height - 8, 150, 0, slow=True)
    expect(canvas).to_have_attribute("data-snowballs", "1")
    assert page.evaluate("document.getElementById('scroll-root').scrollTop") == 0

    # 往上滑（從還沒被滾過的積雪上）：捲到下一頁，不會多出雪球
    swipe(40, height - 8, 0, -300)
    page.wait_for_function("document.getElementById('scroll-root').scrollTop > 0")
    expect(canvas).to_have_attribute("data-snowballs", "1")
