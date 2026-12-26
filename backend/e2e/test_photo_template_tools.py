"""照片管理與模板編輯器：看大圖、多選、拖曳上傳、模板顯示與順序、觸控操作、復原。"""

import re
import time

import pytest
from playwright.sync_api import expect

from conftest import _template_png, photo_file

PHONE = {"viewport": {"width": 390, "height": 844}, "has_touch": True, "is_mobile": True}
DESKTOP = {"viewport": {"width": 1440, "height": 900}}


def _csrf(page) -> dict:
    return {"X-CSRF-Token": page.request.get("/api/auth/csrf").json()["token"]}


def _upload(page, *colors) -> None:
    cards = page.locator(".inc-card")
    page.wait_for_function("document.querySelector('#incomingGrid .inc-card, #incomingGrid .col-span-full')")
    before = cards.count()
    page.set_input_files("#incomingUploadFile", [photo_file(color) for color in colors])
    expect(cards).to_have_count(before + len(colors))


@pytest.fixture
def photos(open_admin):
    """照片頁；每個測試從空的照片列表開始。"""
    def open_page(*colors, **options):
        page = open_admin("photos", **options)
        names = [photo["filename"] for photo in page.request.get("/api/admin/incoming").json()["photos"]]
        if names:
            page.request.post("/api/admin/incoming/delete", data={"filenames": names}, headers=_csrf(page))
        expect(page.locator(".inc-card")).to_have_count(0)
        _upload(page, *colors)
        return page
    return open_page


# ── D2 照片 ──
def test_photo_opens_large_with_time_code_and_original_file(photos):
    page = photos("teal", "navy", **PHONE)
    page.select_option("#navSelect", "stats")
    page.select_option("#navSelect", "photos")
    first, second = (page.locator(".inc-card").nth(index).get_attribute("data-filename") for index in (0, 1))
    page.locator(".inc-thumb-wrap").first.tap()
    viewer = page.locator("#photoViewer")
    expect(viewer).to_be_visible()
    expect(page.locator("#viewerInfo")).to_contain_text(re.compile(r"收到時間 \d{4}-\d\d-\d\d \d\d:\d\d\s*300×200"))
    expect(page.locator("#viewerCode")).to_have_text(page.locator(".inc-card [data-action=delete]").first.get_attribute("data-code"))
    expect(page.locator("#viewerImage")).to_have_attribute("src", f"/static/incoming/{first}")
    with page.expect_download() as download:
        page.click("#viewerDownload")
    assert download.value.suggested_filename == first

    expect(page.locator("#viewerPrev")).to_be_disabled()
    page.click("#viewerNext")
    expect(page.locator("#viewerImage")).to_have_attribute("src", f"/static/incoming/{second}")
    expect(page.locator("#viewerNext")).to_be_disabled()
    page.evaluate("history.back()")  # 手機的上一頁只關閉大圖
    expect(viewer).to_be_hidden()
    expect(page.locator("#page-photos")).to_be_visible()


def test_several_photos_are_picked_and_deleted_together(photos):
    page = photos("teal", "navy", "olive", **PHONE)
    page.click("#incomingSelectBtn")
    delete = page.locator("#incomingDeletePickedBtn")
    page.evaluate("scrollTo(0, 0)")
    expect(delete).to_be_in_viewport()  # 不必捲到最下面才能刪除
    expect(delete).to_be_disabled()
    page.locator(".inc-card").nth(0).tap()
    page.locator(".inc-card").nth(2).tap()
    expect(page.locator("#photoViewer")).to_be_hidden()
    expect(page.locator("#incomingPickedCount")).to_have_text("已選 2 張")
    expect(page.locator(".inc-card.picked")).to_have_count(2)
    page.click("#incomingPickPageBtn")
    expect(delete).to_have_text("刪除 3 張照片")
    page.click("#incomingPickPageBtn")
    expect(delete).to_be_disabled()
    page.locator(".inc-card").nth(0).tap()
    page.locator(".inc-card").nth(2).tap()

    # 換頁或搜尋後選取仍保留，並說明有幾張不在畫面上
    page.fill("#incomingSearch", "沒有這張")
    expect(page.locator(".inc-card")).to_have_count(0)
    delete.click()
    expect(page.locator("#confirmMessage")).to_contain_text("刪除選取的 2 張照片")
    expect(page.locator("#confirmMessage")).to_contain_text("其中 2 張不在目前的畫面上")
    expect(page.locator("#confirmCancelBtn")).to_be_focused()
    page.click("#confirmAcceptBtn")
    expect(page.locator("#toast")).to_have_text("已刪除 2 張照片")
    expect(page.locator("#incomingSelectBar")).to_be_hidden()
    page.fill("#incomingSearch", "")
    expect(page.locator(".inc-card")).to_have_count(1)


def _drop_file(page, target: str) -> None:
    page.evaluate("""target => {
        const data = new DataTransfer();
        const canvas = Object.assign(document.createElement('canvas'), { width: 60, height: 40 });
        const bytes = Uint8Array.from(atob(canvas.toDataURL('image/jpeg').split(',')[1]), c => c.charCodeAt(0));
        data.items.add(new File([bytes], 'dropped.jpg', { type: 'image/jpeg' }));
        for (const type of ['dragover', 'drop']) {
            const event = new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: data });
            document.querySelector(target).dispatchEvent(event);
            if (type === 'dragover') window.hinted = document.getElementById('incomingCard').classList.contains('drag-over');
            if (!event.defaultPrevented) throw new Error('瀏覽器會離開後台去開啟檔案');
        }
    }""", target)


def test_files_dropped_on_the_photo_page_are_uploaded(photos):
    page = photos("teal", **DESKTOP)
    _drop_file(page, "#pageMain")
    assert page.evaluate("window.hinted")
    expect(page.locator(".inc-card")).to_have_count(2)
    page.click('.nav-item[data-page="stats"]')
    _drop_file(page, "#page-stats")
    assert not page.evaluate("window.hinted")
    page.click('.nav-item[data-page="photos"]')
    expect(page.locator(".inc-card")).to_have_count(2)


# ── D7 模板列表 ──
@pytest.fixture
def templates(open_admin):
    """兩個三格模板；結束時刪除。"""
    pages = []

    def open_page(**options):
        page = open_admin("selfie", **options)
        ids = []
        for name in ("甲", "乙"):
            file = {"name": f"{name}.png", "mimeType": "image/png", "buffer": _template_png(3)}
            ids.append(page.request.post("/api/admin/templates", multipart={"file": file}, headers=_csrf(page)).json()["id"])
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector(f'.tpl-item[data-id="{ids[1]}"]')
        page.ids = ids
        pages.append(page)
        return page

    yield open_page
    for page in pages:
        for template_id in page.ids:
            page.request.delete(f"/api/admin/templates/{template_id}", headers=_csrf(page))


def _saved(page, template_id) -> dict:
    return next(tpl for tpl in page.request.get("/api/admin/templates").json()["templates"] if tpl["id"] == template_id)


def test_templates_are_hidden_and_reordered_from_the_list(templates):
    page = templates(**PHONE)
    first, second = (page.locator(f'.tpl-item[data-id="{template_id}"]') for template_id in page.ids)
    second.locator(".toggle-slider").tap()
    expect(page.locator("#toast")).to_have_text("「乙」已不顯示給客人")
    expect(second).to_have_class(re.compile("not-shown"))
    assert _saved(page, page.ids[1])["visible"] is False

    second.locator('[data-move="-1"]').tap()
    expect(page.locator("#toast")).to_have_text("順序已儲存")
    order = page.locator(".tpl-item").evaluate_all("items => items.map(item => item.dataset.id)")
    assert order.index(page.ids[1]) == order.index(page.ids[0]) - 1
    assert [tpl["id"] for tpl in page.request.get("/api/admin/templates").json()["templates"]] == order
    expect(page.locator(".tpl-item").last.locator('[data-move="1"]')).to_be_disabled()


# ── D3–D6 編輯器 ──
def _open_editor(page) -> None:
    page.locator(f'.tpl-item[data-id="{page.ids[0]}"] .tpl-btns .btn-primary').click()
    page.wait_for_selector(".tpl-ed-slot")


def _slots(page) -> list:
    """每個相片框的 [x, y, 寬, 高]；測試模板是 600×900。"""
    return page.locator(".tpl-ed-slot").evaluate_all("""items => items.map(({ style, parentElement }) => {
        const scale = parentElement.offsetWidth / 600;
        return [style.left, style.top, style.width, style.height].map(value => Math.round(parseFloat(value) / scale));
    })""")


def _wait_for_slots(page, expected) -> None:
    """觸控的點擊由瀏覽器稍後才送出，tap() 回來時畫面不一定已經改變。"""
    deadline = time.monotonic() + 5
    while _slots(page) != expected and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    assert _slots(page) == expected


def _center(page, index) -> tuple:
    page.locator(".tpl-ed-slot").nth(index).scroll_into_view_if_needed()
    box = page.locator(".tpl-ed-slot").nth(index).bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def _swipe(page, x, y, dx, dy) -> None:
    """真正的觸控拖曳（瀏覽器自己決定要捲動還是交給頁面）。"""
    touch = page.context.new_cdp_session(page)
    touch.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    for step in range(1, 9):
        touch.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x + dx * step / 8, "y": y + dy * step / 8}]})
    touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def test_frames_are_edited_by_touch_and_undone(templates):
    page = templates(**PHONE)
    _open_editor(page)
    before = _slots(page)
    undo, redo = page.locator('[data-ed-action="undo"]'), page.locator('[data-ed-action="redo"]')

    # 還沒選取時滑動是捲動頁面，相片框不動也不會被選取
    top = page.evaluate("scrollY")
    _swipe(page, *_center(page, 1), 0, -150)
    page.wait_for_function("top => scrollY > top + 50", arg=top)
    assert _slots(page) == before
    expect(page.locator(".tpl-ed-slot.sel")).to_have_count(0)

    # 多選：點兩個框，靠左對齊與同尺寸可以使用
    page.locator("#tplEdMultiBtn").tap()
    page.touchscreen.tap(*_center(page, 0))
    page.touchscreen.tap(*_center(page, 1))
    expect(page.locator("#tplEdMulti")).to_contain_text("已選 2 個相片框")
    page.touchscreen.tap(*_center(page, 1))  # 再點一次取消選取
    expect(page.locator(".tpl-ed-slot.sel")).to_have_count(1)
    page.touchscreen.tap(*_center(page, 1))

    # 選取後拖曳，兩個框一起移動
    _swipe(page, *_center(page, 0), 0, 25)
    expect(undo).to_be_enabled()
    moved = _slots(page)
    assert moved[0][1] - before[0][1] == moved[1][1] - before[1][1] > 0
    assert moved[2] == before[2]
    aligned = [moved[0], [moved[1][0], moved[0][1], *moved[1][2:]], moved[2]]
    align = page.locator('[data-ed-action="align-top"]')
    align.scroll_into_view_if_needed()
    page.wait_for_timeout(200)  # 工具列剛捲動的那一刻，瀏覽器會把觸控當成捲動而不送出點擊
    align.tap()
    _wait_for_slots(page, aligned)

    undo.tap()
    _wait_for_slots(page, moved)
    undo.tap()
    _wait_for_slots(page, before)
    expect(undo).to_be_disabled()
    expect(page.locator("#tplEdActions")).not_to_have_attribute("data-unsaved", re.compile("."))
    redo.tap()
    redo.tap()
    _wait_for_slots(page, aligned)
    expect(redo).to_be_disabled()


def test_numbers_are_checked_after_leaving_the_field(templates):
    page = templates(**DESKTOP)
    _open_editor(page)
    page.locator(".tpl-ed-slot").first.click()
    x, y, width, height = _slots(page)[0]
    field = page.locator('[data-prop="width"]')
    field.fill("")
    field.press_sequentially("2")
    expect(field).to_have_value("2")  # 打到一半不會被改掉
    assert _slots(page)[0] == [x, y, width, height]
    field.press_sequentially("00")
    field.press("Enter")
    assert _slots(page)[0][2] == 200
    field.fill("99999")
    page.locator('[data-prop="x"]').focus()
    expect(field).to_have_value("600")
    field.fill("")
    field.blur()
    expect(field).to_have_value("600")
    # 數字還在欄位裡就點另一個框：套用到原本的框，不影響新選的框
    field.fill("300")
    third = _slots(page)[2]
    page.locator(".tpl-ed-slot").nth(2).click()
    assert _slots(page)[0][2] == 300
    assert _slots(page)[2] == third

    page.keyboard.press("Control+z")
    page.keyboard.press("Control+z")
    assert _slots(page)[0][2] == 200
    page.keyboard.press("Control+Shift+z")
    assert _slots(page)[0][2] == 600
    page.locator(".tpl-ed-slot").nth(2).click()
    for _ in range(5):
        page.keyboard.press("ArrowRight")  # 連續按方向鍵算同一步
    page.keyboard.press("Control+z")
    assert _slots(page)[2] == third


def test_frame_numbers_follow_the_shooting_order(templates):
    page = templates(**DESKTOP)
    _open_editor(page)
    numbers = page.locator(".tpl-ed-num")
    expect(numbers).to_have_text(["1", "2", "3"])
    page.locator("#tplEdOrder li").first.get_by_label("往後").click()
    expect(numbers).to_have_text(["2", "1", "3"])
    page.locator(".tpl-ed-slot").first.click()
    expect(page.locator("#tplEdPropsTitle")).to_have_text("第 2 張照片的相片框")
    # 三個框排成同一列並共用照片：數字相同
    for index in range(3):
        page.locator(".tpl-ed-slot").nth(index).click()
        for prop, value in (("width", 150), ("height", 150), ("x", index * 200), ("y", 700)):
            page.fill(f'[data-prop="{prop}"]', str(value))
            page.press(f'[data-prop="{prop}"]', "Enter")
    page.click('[data-share="rows"]')
    expect(numbers).to_have_text(["1", "1", "1"])
    expect(page.locator("#tplEdOrder li")).to_have_text([re.compile("第 1 張（3 個相片框共用）")])
    page.click('[data-ed-action="undo"]')
    expect(numbers).to_have_text(["2", "1", "3"])
    page.click('[data-share="rows"]')
    page.click("#tplEdSave")
    expect(page.locator("#toast")).to_have_text("模板已儲存")
    assert [slot["photo"] for slot in _saved(page, page.ids[0])["slots"]] == [1, 1, 1]
