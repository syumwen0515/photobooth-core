"""照片管理（資料、多選刪除）與模板的顯示、順序。"""

import io
import json
import os

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import auth, config, main, realtime, site_settings, template_store
from app.services import template_service
from mfa_helpers import operator_session, send_codes

ADMIN = config.API_ADMIN_PREFIX
PASSWORD = "admin-password-123"
IDS = [f"tpl_{index:012x}" for index in range(3)]


@pytest.fixture
def client(tmp_path, monkeypatch):
    auth._sessions.clear()
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json")
    auth.add_account("admin", PASSWORD)
    admin = TestClient(main.app)
    admin.cookies.set(config.SESSION_COOKIE_NAME, operator_session())
    admin.headers["X-CSRF-Token"] = admin.get("/api/auth/csrf").json()["token"]
    yield send_codes(admin)
    auth._sessions.clear()


@pytest.fixture
def incoming(tmp_path, monkeypatch):
    folder = tmp_path / "incoming"
    folder.mkdir()
    monkeypatch.setattr(config, "INCOMING_DIR", folder)
    monkeypatch.setattr("app.photo_library._forget", lambda _names: None)
    return folder


def _photo(size=(80, 60), orientation=None, taken=None) -> bytes:
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    if taken:
        exif.get_ifd(0x8769)[0x9003] = taken
    buffer = io.BytesIO()
    Image.new("RGB", size, "teal").save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


# ── 看大圖的資料 ──
def test_photo_info_shows_upright_size_and_camera_time(client, incoming):
    content = _photo(orientation=6, taken="2026:12:25 15:30:10")
    (incoming / "1766676600000_IMG_1.jpg").write_bytes(content)
    info = client.get(f"{ADMIN}/incoming/1766676600000_IMG_1.jpg/info").json()
    assert info == {"width": 60, "height": 80, "taken_at": "2026-12-25T15:30:10",
                    "size": len(content), "received_at": 1766676600.0}


@pytest.mark.parametrize("taken", [None, "0000:00:00 00:00:00", "not a date"])
def test_photo_without_camera_time_falls_back_to_when_it_arrived(client, incoming, taken):
    path = incoming / "camera.jpg"
    path.write_bytes(_photo(taken=taken))
    os.utime(path, (1_700_000_000, 1_700_000_000))
    info = client.get(f"{ADMIN}/incoming/camera.jpg/info").json()
    assert (info["taken_at"], info["received_at"]) == (None, 1_700_000_000)


def test_broken_or_missing_photo_info(client, incoming):
    (incoming / "bad.jpg").write_bytes(b"not an image")
    assert client.get(f"{ADMIN}/incoming/bad.jpg/info").json()["width"] is None
    assert client.get(f"{ADMIN}/incoming/none.jpg/info").status_code == 404
    assert TestClient(main.app).get(f"{ADMIN}/incoming/bad.jpg/info").status_code == 401


# ── 多選刪除 ──
def test_selected_photos_are_deleted_and_announced_once(client, incoming, monkeypatch):
    sent = []

    async def record(message):
        sent.append(message)

    monkeypatch.setattr(realtime.manager, "broadcast", record)
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (incoming / name).write_bytes(b"x")
    names = ["a.jpg", "c.jpg", "a.jpg", "already-gone.jpg"]
    response = client.post(f"{ADMIN}/incoming/delete", json={"filenames": names, "password": PASSWORD})
    assert response.json() == {"deleted": ["a.jpg", "c.jpg"], "errors": [], "count": 2}
    assert [path.name for path in incoming.iterdir()] == ["b.jpg"]
    assert sent == [{"type": "photos_deleted", "count": 2}]


@pytest.mark.parametrize("names, status", [
    ([], 422), (["x.jpg"] * (config.INCOMING_DELETE_MAX + 1), 422), (["b.jpg", "../accounts.json"], 400),
])
def test_bad_selection_deletes_nothing(client, incoming, names, status):
    (incoming / "b.jpg").write_bytes(b"x")
    assert client.post(f"{ADMIN}/incoming/delete", json={"filenames": names, "password": PASSWORD}).status_code == status
    assert (incoming / "b.jpg").exists()


# ── 模板的顯示與順序 ──
@pytest.fixture
def templates(tmp_path, monkeypatch):
    """修改前就存在的資料檔：沒有 visible 欄位。"""
    monkeypatch.setattr(config, "TEMPLATES_META_FILE", tmp_path / "templates.json")
    slots = [{"slot_id": 1, "x": 0, "y": 0, "width": 50, "height": 50}]
    config.TEMPLATES_META_FILE.write_text(json.dumps({
        template_id: {"id": template_id, "name": f"模板{index}", "width": 100, "height": 100, "slots": slots}
        for index, template_id in enumerate(IDS)
    }), encoding="utf-8")
    monkeypatch.setattr(site_settings, "load_selfie_config", lambda: {**config.SELFIE_CONFIG_DEFAULTS, "enabled": True})
    template_store.clear_cache()
    yield config.TEMPLATES_META_FILE
    template_store.clear_cache()


def _guest_ids(client):
    return [tpl["id"] for tpl in client.get(f"{config.API_CUSTOMER_PREFIX}/templates").json()["templates"]]


def test_old_templates_stay_visible_in_the_same_order(client, templates):
    assert _guest_ids(client) == IDS
    assert all(tpl["visible"] for tpl in client.get(f"{ADMIN}/templates").json()["templates"])


def test_hidden_template_leaves_the_guest_page_only(client, templates):
    before = template_service.photo_groups(template_store.load_templates()[IDS[1]])
    assert client.put(f"{ADMIN}/templates/{IDS[1]}", json={"visible": False}).json()["visible"] is False
    assert _guest_ids(client) == [IDS[0], IDS[2]]
    assert len(client.get(f"{ADMIN}/templates").json()["templates"]) == 3
    # 改其他內容不影響開關；正在用這個模板拍照的客人仍能完成
    assert client.put(f"{ADMIN}/templates/{IDS[1]}", json={"name": "新名稱"}).json()["visible"] is False
    assert template_service.photo_groups(template_store.get_template_or_404(IDS[1])) == before
    client.put(f"{ADMIN}/templates/{IDS[1]}", json={"visible": True})
    assert _guest_ids(client) == IDS


def test_template_order_is_saved_for_guests(client, templates):
    order = [IDS[2], IDS[0], IDS[1]]
    assert client.put(f"{ADMIN}/templates/order", json={"template_ids": order}).status_code == 200
    template_store.clear_cache()
    assert _guest_ids(client) == order


@pytest.mark.parametrize("order", [IDS[:2], [*IDS, IDS[0]], [*IDS[:2], "tpl_ffffffffffff"]])
def test_outdated_order_is_refused(client, templates, order):
    response = client.put(f"{ADMIN}/templates/order", json={"template_ids": order})
    assert response.status_code == 409
    assert "重新整理" in response.json()["detail"]
    assert _guest_ids(client) == IDS
