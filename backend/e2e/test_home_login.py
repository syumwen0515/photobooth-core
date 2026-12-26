"""首頁的公告與公開相簿、登入頁，以及禁止儲存資料的瀏覽器。"""

import io
import re

import pytest
from PIL import Image
from playwright.sync_api import expect

from conftest import ADMIN_PASSWORD, admin_of, fill_second_factor, log_in

PHONE = {"width": 390, "height": 844}
BLOCK_STORAGE = "Object.defineProperty(window, 'localStorage', { get() { throw new DOMException('denied', 'SecurityError'); } });"


def _jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (60, 90), (90, 120, 160)).save(buffer, "JPEG")
    return buffer.getvalue()


@pytest.fixture
def gallery(new_page):
    """以假資料代替相簿 API；改 names 後呼叫 refresh() 就會重新查詢，不必等 60 秒。"""
    page = new_page(viewport=PHONE)
    page.names, page.broken, page.requests = [f"p{n:03}.jpg" for n in range(130)], set(), []

    def listing(route, request):
        offset = int(re.search(r"offset=(\d+)", request.url).group(1))
        page.requests.append(offset)
        if page.names is None:
            return route.fulfill(status=503, json={"detail": ""})
        return route.fulfill(json={"enabled": True, "photos": page.names[offset:offset + 60], "count": len(page.names), "wm_version": "1"})

    def thumb(route, request):
        name = request.url.split("/")[-1].split("?")[0]
        if name in page.broken:
            return route.fulfill(status=500, body="")
        return route.fulfill(body=_jpeg(), content_type="image/jpeg")

    page.route("**/api/gallery?*", listing)
    page.route("**/api/gallery/thumb/*", thumb)
    page.refresh = lambda: page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    return page


def _open_gallery(page) -> None:
    page.goto("/", wait_until="domcontentloaded")
    page.click("#scroll-hint")
    page.wait_for_selector('.gallery-item[data-state="ready"]')


def test_gallery_loads_in_batches_and_follows_changes(gallery):
    _open_gallery(gallery)
    tiles = gallery.locator(".gallery-item")
    expect(tiles).to_have_count(60)
    gallery.evaluate("document.getElementById('gallery-body').scrollTo(0, 1e6)")
    expect(tiles).to_have_count(120)
    gallery.evaluate("document.getElementById('gallery-body').scrollTo(0, 1e6)")
    expect(tiles).to_have_count(130)
    assert gallery.requests == [0, 60, 120]
    gallery.names = ["new.jpg", *(name for name in gallery.names if name != "p001.jpg")]
    gallery.refresh()
    expect(tiles.first).to_have_attribute("data-name", "new.jpg")
    expect(gallery.locator('[data-name="p001.jpg"]')).to_have_count(0)
    expect(tiles).to_have_count(130)


def test_gallery_photo_can_be_enlarged_and_closed_with_back(gallery):
    _open_gallery(gallery)
    box = gallery.locator("#lightbox")
    gallery.locator(".gallery-item").first.click()
    expect(box).to_be_visible()
    expect(gallery.locator("#lightbox-photo")).to_have_attribute("width", "60")
    expect(gallery.locator("#lightbox-prev")).to_be_disabled()
    gallery.click("#lightbox-next")
    expect(gallery.locator("#lightbox-prev")).to_be_enabled()
    gallery.evaluate("history.back()")
    expect(box).to_be_hidden()
    assert gallery.url.endswith("/")
    gallery.locator(".gallery-item").first.click()
    gallery.keyboard.press("Escape")
    expect(box).to_be_hidden()


LIGHTBOX_STATE = """() => {
    const photo = document.getElementById('lightbox-photo');
    const style = getComputedStyle(photo);
    const [top, right, bottom, left] = style.clipPath === 'none' ? [0, 0, 0, 0]
        : (v => [v[0], v[1] ?? v[0], v[2] ?? v[0], v[3] ?? v[1] ?? v[0]])(style.clipPath.match(/[\\d.]+/g).map(Number));
    const box = photo.getBoundingClientRect(), scale = box.width / photo.offsetWidth;
    return [box.left + left * scale, box.top + top * scale, box.right - right * scale, box.bottom - bottom * scale];
}"""


def _seek_lightbox(page, progress: float) -> list[float]:
    """把放大動畫停在某個進度，回傳看得到的照片範圍。"""
    page.evaluate("""progress => document.getElementById('lightbox').getAnimations({ subtree: true }).forEach(motion => {
        motion.pause();
        motion.currentTime = motion.effect.getTiming().duration * progress;
    })""", progress)
    return page.evaluate(LIGHTBOX_STATE)


def test_gallery_photo_grows_out_of_its_tile_and_shrinks_back(gallery):
    # 動畫放慢，才能在過程中停下來量位置
    gallery.add_init_script("""const animate = Element.prototype.animate;
        Element.prototype.animate = function (frames, options) { return animate.call(this, frames, { ...options, duration: 60000 }); };""")
    _open_gallery(gallery)
    tile = gallery.locator(".gallery-item").nth(1)
    expect(tile).to_have_attribute("data-state", "ready")
    tile.click()
    expect(tile).to_have_class(re.compile("lifted"))
    box = tile.bounding_box()
    edges = [box["x"], box["y"], box["x"] + box["width"], box["y"] + box["height"]]
    assert _seek_lightbox(gallery, 0) == pytest.approx(edges, abs=1.5)
    widths = [(lambda r: r[2] - r[0])(_seek_lightbox(gallery, step)) for step in (0, 0.2, 0.4, 0.7, 0.999)]
    assert widths == sorted(widths) and widths[-1] > 2 * widths[0]

    gallery.keyboard.press("Escape")
    start = _seek_lightbox(gallery, 0)
    assert start[2] - start[0] == pytest.approx(widths[-1], abs=2)  # 從目前的位置縮回去，不會跳一下
    assert _seek_lightbox(gallery, 0.9999) == pytest.approx(edges, abs=1.5)
    gallery.evaluate("document.getElementById('lightbox').getAnimations({ subtree: true }).forEach(motion => motion.finish())")
    expect(gallery.locator("#lightbox")).to_be_hidden()
    expect(gallery.locator(".lifted")).to_have_count(0)


def test_gallery_skips_the_animation_when_motion_is_reduced(gallery):
    gallery.emulate_media(reduced_motion="reduce")
    _open_gallery(gallery)
    gallery.locator(".gallery-item").first.click()
    expect(gallery.locator("#lightbox-photo")).to_have_attribute("width", "60")
    assert gallery.evaluate("document.getElementById('lightbox').getAnimations({ subtree: true }).length") == 0
    gallery.keyboard.press("Escape")
    expect(gallery.locator("#lightbox")).to_be_hidden()


def test_gallery_failures_offer_a_retry(gallery):
    names, gallery.names = gallery.names[:3], None
    gallery.broken = {"p001.jpg"}
    gallery.goto("/", wait_until="domcontentloaded")
    gallery.click("#scroll-hint")
    expect(gallery.locator("#gallery-empty")).to_contain_text("照片載入失敗")
    gallery.names = names
    gallery.click("#gallery-retry")
    expect(gallery.locator("#gallery-empty")).to_be_hidden()
    failed = gallery.locator('[data-name="p001.jpg"]')
    expect(failed).to_have_attribute("data-failed", "點一下重試")
    gallery.broken = set()
    failed.click()
    expect(failed).to_have_attribute("data-state", "ready")
    expect(gallery.locator("#lightbox")).to_be_hidden()


def test_closed_announcement_returns_only_when_it_changes(new_page):
    page = new_page(viewport=PHONE)
    notice = {"enabled": True, "content_html": "<p>第一則</p>", "version": "a"}
    page.route("**/api/announcement", lambda route: route.fulfill(json=notice))
    popup = page.locator("#announcementPopup")
    page.goto("/", wait_until="domcontentloaded")
    page.click("#announcementClose")
    with page.expect_response("**/api/announcement"):
        page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(200)
    expect(popup).to_be_hidden()
    notice.update(content_html="<p>第二則</p>", version="b")
    page.reload(wait_until="domcontentloaded")
    expect(popup).to_contain_text("第二則")


def test_login_explains_errors_and_returns_to_the_same_page(new_page):
    page = new_page(viewport=PHONE)
    error = page.locator("#errorMsg")
    page.goto("/admin#backup", wait_until="domcontentloaded")
    assert page.url.endswith("/login#backup")
    expect(page.locator("#loginNotice")).to_be_hidden()
    page.fill("#username", "admin")
    page.fill("#password", "wrong-password")
    page.click("#pwToggle")
    expect(page.locator("#password")).to_have_attribute("type", "text")
    page.click("#loginBtn")
    expect(error).to_have_text("帳號或密碼錯誤")
    page.route("**/api/auth/login", lambda route: route.abort())
    page.click("#loginBtn")
    expect(error).to_contain_text("連不到伺服器")
    page.unroute("**/api/auth/login")
    page.fill("#password", ADMIN_PASSWORD)
    page.route("**/api/auth/mfa/stage", lambda route: route.fulfill(json={"stage": None}))
    page.click("#loginBtn")
    expect(error).to_contain_text("Cookie")  # 密碼正確但瀏覽器不留 Cookie
    page.unroute("**/api/auth/mfa/stage")
    page.click("#loginBtn")
    page.route("**/api/auth/me", lambda route: route.fulfill(status=401, json={"detail": ""}))
    fill_second_factor(page, admin_of(page).second_factor())
    expect(error).to_contain_text("Cookie")  # 第二步完成後同樣說明
    page.unroute("**/api/auth/me")
    page.click("#codeForm button[type=submit]")
    expect(error).to_contain_text("請重新輸入密碼")
    page.fill("#password", ADMIN_PASSWORD)
    page.click("#loginBtn")
    fill_second_factor(page, {"code": admin_of(page).totp()})
    page.wait_for_selector("#page-backup:visible")

    # 服務重開或逾時：瀏覽器還帶著舊的 Cookie
    page.context.add_cookies([{"name": "pb_session", "value": "gone", "url": page.url.split("/admin")[0]}])
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#loginNotice")).to_contain_text("請重新登入")
    assert page.url.endswith("#backup")


def test_logging_out_is_not_reported_as_an_expired_session(new_page):
    page = new_page()
    log_in(page)
    expect(page.locator("#liveOffline")).to_be_hidden()

    def slow_reply(route):
        # 伺服器已經登出並切斷即時更新，回覆卻晚到
        response = route.fetch()
        page.wait_for_timeout(500)
        route.fulfill(response=response)

    page.route("**/api/auth/logout", slow_reply)
    page.click("#logoutBtn")
    page.wait_for_url(re.compile(r"/login"), wait_until="domcontentloaded")
    assert page.url.endswith("/login")
    expect(page.locator("#loginNotice")).to_be_hidden()


def test_a_revoked_session_still_explains_why(new_page):
    page = new_page()
    log_in(page)
    page.evaluate("axios.post('/api/auth/logout')")  # 不是按登出按鈕，等同在別處失效
    page.wait_for_url(re.compile(r"reason=expired"), wait_until="domcontentloaded")


def test_login_fits_a_phone_held_sideways(new_page):
    page = new_page(viewport={"width": 667, "height": 320})
    page.goto("/login", wait_until="domcontentloaded")
    page.locator("#loginBtn").scroll_into_view_if_needed()
    expect(page.locator("#loginBtn")).to_be_in_viewport(ratio=1)
    page.locator(".wa-back-link").scroll_into_view_if_needed()
    expect(page.locator(".wa-back-link")).to_be_in_viewport(ratio=1)


def test_pages_work_when_the_browser_blocks_storage(new_page, selfie_event):
    page = new_page(viewport=PHONE)
    page.add_init_script(BLOCK_STORAGE)
    for path, ready in (("/", "#scroll-hint"), ("/app", ".tpl-card"), ("/pickup", "#pk-submit")):
        page.goto(path, wait_until="domcontentloaded")
        page.wait_for_selector(ready)
    page.click("#pb-theme-toggle")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    log_in(page)
