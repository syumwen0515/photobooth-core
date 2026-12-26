"""客人自拍與取件的例外情況：相機不能用、版型中途修改、相簿照片裁切、找回取件碼、平板切換語言。"""

import io
import re

import pytest
from conftest import ADMIN_PASSWORD, _template_png
from PIL import Image
from playwright.sync_api import expect

PHONE = {"width": 390, "height": 844}
_NO_CAMERA_API = "Object.defineProperty(navigator, 'mediaDevices', {value: undefined})"
_DENY_CAMERA = """
    window.cameraAllowed = false;
    const real = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = options => window.cameraAllowed
        ? real(options) : Promise.reject(new DOMException('denied', 'NotAllowedError'));
"""


@pytest.fixture(scope="module")
def admin_api(selfie_event, browser, server):
    """整個檔案共用一次登入，避免碰到登入次數限制。"""
    context = browser.new_context(base_url=server)
    api = context.request
    headers = {"X-CSRF-Token": api.get("/api/auth/csrf").json()["token"]}
    login = api.post("/api/auth/login", data={"username": "admin", "password": ADMIN_PASSWORD}, headers=headers)
    assert login.ok, login.text()
    yield api, {"X-CSRF-Token": api.get("/api/auth/csrf").json()["token"]}
    context.close()


@pytest.fixture
def event(admin_api):
    """另外上傳兩格版型；測試可以改版型與開關，結束後恢復。"""
    api, headers = admin_api

    class Event:
        template = api.post("/api/admin/templates", headers=headers, multipart={
            "file": {"name": "兩格.png", "mimeType": "image/png", "buffer": _template_png(2)}}).json()

        def set_slots(self, count):
            slots = [{"slot_id": n + 1, "x": 50, "y": 40 + 200 * n, "width": 500, "height": 180, "photo": n + 1}
                     for n in range(count)]
            assert api.put(f"/api/admin/templates/{self.template['id']}", data={"slots": slots}, headers=headers).ok

        def delete(self):
            return api.delete(f"/api/admin/templates/{self.template['id']}", headers=headers)

        def set_open(self, enabled):
            assert api.post("/api/admin/selfie-settings", data={"enabled": enabled}, headers=headers).ok

        def picked(self):
            return api.get("/api/admin/stats").json()["totals"]["picked"]

    current = Event()
    yield current
    current.delete()
    current.set_open(True)


def _open_app(page, event, address="/app"):
    page.goto(address, wait_until="domcontentloaded")
    page.click(f".tpl-card[data-id={event.template['id']}]")


def _shoot(page, count):
    before = page.locator(".shot").count()
    for number in range(before + 1, before + count + 1):
        page.click("#btn-shoot")
        expect(page.locator(".shot")).to_have_count(number)


def _photo(colours, size=(600, 300), name="p.png"):
    """由左到右分成幾個色塊的照片。"""
    image = Image.new("RGB", size)
    width = size[0] // len(colours)
    for index, colour in enumerate(colours):
        image.paste(colour, (index * width, 0, (index + 1) * width, size[1]))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return {"name": name, "mimeType": "image/png", "buffer": buffer.getvalue()}


def test_phone_result_fits_one_screen_and_the_code_is_remembered(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    _shoot(page, 2)
    page.click("#btn-submit")
    # 使用者要求：手機的結果頁不放成品，避免太長
    page.wait_for_selector("#view-result:visible")
    expect(page.locator("#result-photo")).to_be_hidden()
    assert page.evaluate("document.documentElement.scrollHeight <= innerHeight")
    code = page.text_content("#result-code")
    link, qr = page.locator("#result-link").bounding_box(), page.locator("#result-qr").bounding_box()
    assert link["y"] < qr["y"]

    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#last-pickup-link")).to_have_attribute("href", f"/download/{code}")
    page.click("#btn-clear-last")
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector("#view-select:visible")
    expect(page.locator("#last-pickup")).to_be_hidden()


def test_shared_tablet_keeps_no_code_and_resets_the_language(event, new_page):
    page = new_page(viewport={"width": 1024, "height": 768}, permissions=["camera"])
    page.clock.install()
    _open_app(page, event, "/app?kiosk=1")
    page.click("#btn-lang")
    expect(page.locator("#btn-shoot")).to_have_text("Shoot")
    _shoot(page, 2)
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")
    expect(page.locator("#result-link")).to_be_hidden()
    expect(page.locator("#result-photo")).not_to_have_js_property("naturalWidth", 0)
    assert page.evaluate("localStorage.getItem('pb-last-pickup')") is None
    page.clock.run_for(65_000)
    page.wait_for_selector("#view-select:visible")
    expect(page.locator(".title")).to_have_text("自拍拍貼")
    # 停在開始畫面時，切換過的語言也會恢復
    page.click("#btn-lang")
    expect(page.locator(".title")).to_have_text("Selfie Photo Booth")
    page.clock.run_for(65_000)
    expect(page.locator(".title")).to_have_text("自拍拍貼")
    assert page.evaluate("localStorage.getItem('pb-lang')") == "zh-TW"


def test_phone_has_no_language_button(event, new_page):
    page = new_page(viewport=PHONE)
    page.goto("/app", wait_until="domcontentloaded")
    page.wait_for_selector("#view-select:visible")
    expect(page.locator("#btn-lang")).to_be_hidden()


def test_denied_camera_can_be_reopened_or_replaced_by_the_library(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    page.add_init_script(_DENY_CAMERA)
    _open_app(page, event)
    expect(page.locator("#cam-help-title")).to_have_text("瀏覽器沒有允許使用相機。")
    expect(page.locator("#btn-shoot")).to_be_hidden()
    expect(page.locator("#btn-upload")).to_be_visible()
    page.evaluate("window.cameraAllowed = true")
    page.click("#btn-reopen-cam")
    expect(page.locator("#cam-help")).to_be_hidden()
    _shoot(page, 1)


def test_browser_without_camera_can_still_use_the_library(event, new_page):
    page = new_page(viewport=PHONE)
    page.add_init_script(_NO_CAMERA_API)
    _open_app(page, event)
    expect(page.locator("#cam-help-title")).to_contain_text("Safari 或 Chrome")
    expect(page.locator("#btn-reopen-cam")).to_be_hidden()
    page.set_input_files("#file-input", [_photo(["red"], (750, 570)), _photo(["blue"], (750, 570))])
    for _ in range(2):
        if page.locator("#btn-crop-done").is_visible():
            page.click("#btn-crop-done")
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")


def test_interrupted_camera_reopens_by_itself(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    page.wait_for_selector("#btn-shoot:visible")
    page.evaluate("""() => {
        window.lost = document.getElementById('cam-video').srcObject;
        const track = window.lost.getVideoTracks()[0];
        track.stop();
        track.dispatchEvent(new Event('ended'));
    }""")
    page.wait_for_function("""() => {
        const stream = document.getElementById('cam-video').srcObject;
        return stream && stream !== window.lost && stream.getVideoTracks()[0].readyState === 'live';
    }""")
    _shoot(page, 1)


def test_rear_camera_is_not_mirrored(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    page.add_init_script("""
        const real = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
        let facing;
        navigator.mediaDevices.getUserMedia = options => { facing = options.video.facingMode; return real(options); };
        navigator.mediaDevices.enumerateDevices = async () => [{kind: 'videoinput'}, {kind: 'videoinput'}];
        MediaStreamTrack.prototype.getSettings = () => ({facingMode: facing});
        window.flips = 0;
        const scale = CanvasRenderingContext2D.prototype.scale;
        CanvasRenderingContext2D.prototype.scale = function (x, y) { if (x < 0) window.flips += 1; return scale.call(this, x, y); };
    """)
    _open_app(page, event)
    video = page.locator("#cam-video")
    expect(video).to_have_class("cam-video mirror")
    _shoot(page, 1)
    assert page.evaluate("window.flips") == 1
    page.click("#btn-switch")
    expect(video).to_have_class("cam-video")
    _shoot(page, 1)
    assert page.evaluate("window.flips") == 1


def test_dragging_a_library_photo_changes_what_is_kept(event, new_page):
    """寬照片放進較窄的相片框：往右拖到底，留下的是照片左側的紅色。"""
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    page.set_input_files("#file-input", [
        _photo(["red", "lime", "blue"], (1800, 300)), _photo(["red", "lime", "blue"], (1800, 300)), _photo(["red"])])
    expect(page.locator("#notice")).to_have_text("選了 3 張，只使用前 2 張")
    box = page.locator("#crop-img").bounding_box()
    page.mouse.move(box["x"] + 20, box["y"] + 50)
    page.mouse.down()
    page.mouse.move(box["x"] + 340, box["y"] + 50, steps=5)
    page.mouse.move(box["x"] + 1200, box["y"] + 50, steps=5)
    page.mouse.up()
    page.click("#btn-crop-done")
    page.click("#btn-crop-done")   # 第二張不調整，維持置中
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")
    photo = page.context.request.get(f"/api/photo/{page.text_content('#result-code')}")
    with Image.open(io.BytesIO(photo.body())) as image:
        top, bottom = image.convert("RGB").getpixel((300, 200)), image.convert("RGB").getpixel((300, 620))
    assert top[0] > 200 and top[1] < 60
    assert bottom[1] > 200 and bottom[0] < 60


def test_unreadable_photo_is_explained(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    page.set_input_files("#file-input", {"name": "a.heic", "mimeType": "image/heic", "buffer": b"not a photo"})
    expect(page.locator("#error")).to_contain_text("有 1 張照片無法讀取")


@pytest.mark.parametrize("slots", [1, 3])
def test_photos_survive_a_layout_change(event, new_page, slots):
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    _shoot(page, 2)
    event.set_slots(slots)
    page.click("#btn-submit")
    expect(page.locator("#notice")).to_contain_text("版型剛剛更新過")
    expect(page.locator(".shot")).to_have_count(2)
    if slots == 1:
        page.locator(".shot").first.click()
        expect(page.locator(".shot")).to_have_count(1)
    else:
        _shoot(page, 1)
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")


def test_deleted_layout_lets_the_guest_pick_another(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    _shoot(page, 2)
    event.delete()
    page.click("#btn-submit")
    page.wait_for_selector("#view-select:visible")
    expect(page.locator("#notice")).to_contain_text("這個版型已經停用")
    page.locator(".tpl-card").first.click()   # 三格版型：已拍的兩張還在，只要再拍一張
    expect(page.locator(".shot")).to_have_count(2)
    _shoot(page, 1)
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")


def test_offline_submit_keeps_the_photos(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    _shoot(page, 2)
    page.context.set_offline(True)
    page.click("#btn-submit")
    expect(page.locator("#error")).to_contain_text("網路連線中斷")
    page.context.set_offline(False)
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")


def test_back_gesture_asks_before_losing_photos(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"])
    _open_app(page, event)
    page.wait_for_selector("#btn-shoot:visible")
    page.evaluate("history.back()")   # 還沒拍：直接回選版型
    page.wait_for_selector("#view-select:visible")
    page.click(f".tpl-card[data-id={event.template['id']}]")
    _shoot(page, 1)
    page.evaluate("history.back()")
    page.click("#btn-leave-stay")
    expect(page.locator(".shot")).to_have_count(1)
    page.evaluate("history.back()")
    page.click("#btn-leave-go")
    page.wait_for_selector("#view-select:visible")
    expect(page.locator(".shot")).to_have_count(0)


def test_waiting_page_opens_by_itself(event, new_page):
    event.set_open(False)
    page = new_page(viewport=PHONE)
    page.clock.install()
    page.goto("/app", wait_until="domcontentloaded")
    page.wait_for_selector("#view-closed:visible")
    event.set_open(True)
    page.clock.run_for(31_000)
    page.wait_for_selector("#view-select:visible")


def test_download_page_counts_only_after_saving_and_allows_long_press(event, new_page):
    page = new_page(viewport=PHONE, permissions=["camera"], accept_downloads=True)
    _open_app(page, event)
    _shoot(page, 2)
    page.click("#btn-submit")
    page.wait_for_selector("#view-result:visible")
    before = event.picked()
    page.click("#result-link")
    page.wait_for_url("**/download/*", wait_until="domcontentloaded")
    # 縮圖（480px 寬）換成原圖後，長按存到的才是原圖
    expect(page.locator("#photo-img")).to_have_js_property("naturalWidth", 600)
    assert event.picked() == before
    assert page.evaluate("""() => {
        const image = document.getElementById('photo-img');
        const box = image.getBoundingClientRect();
        const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
        return hit === image && image.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true}));
    }""")
    with page.expect_response(re.compile(r"/picked$")) as response, page.expect_download() as download:
        page.keyboard.press("Control+s")
    assert response.value.status == 204
    assert download.value.suggested_filename.startswith("photo_")
    assert event.picked() == before + 1
    expect(page.locator(".dl-next a")).to_have_count(2)
