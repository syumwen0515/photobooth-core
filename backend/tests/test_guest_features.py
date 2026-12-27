"""離線登入、儲存空間提醒、公開相簿單張隱藏、自拍頁設定與活動統計。"""
import io
import json
import shutil
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import (
    app_state, auth, config, main, photo_library, photo_stats, pickup_codes, rate_limits, site_settings,
    template_store, web,
)

ADMIN = config.API_ADMIN_PREFIX
CUSTOMER = config.API_CUSTOMER_PREFIX
_real_save = photo_stats._save


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (640, 480), (200, 30, 30)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name, value in {
        "INCOMING_DIR": "incoming", "TEMPLATES_DIR": "templates", "THUMB_DIR": "thumbs",
        "PHOTO_CODES_FILE": "photo_codes.json", "TEMPLATES_META_FILE": "templates.json",
        "SELFIE_CONFIG_FILE": "selfie.json", "GALLERY_CONFIG_FILE": "gallery.json",
        "GALLERY_HIDDEN_FILE": "gallery_hidden.json", "PHOTO_STATS_FILE": "photo_stats.json",
    }.items():
        path = tmp_path / value
        if name.endswith("_DIR"):
            path.mkdir()
        monkeypatch.setattr(config, name, path)
    monkeypatch.setattr(pickup_codes, "code_by_file", {})
    monkeypatch.setattr(pickup_codes, "code_to_file", {})
    monkeypatch.setattr(template_store, "templates_cache", None)
    monkeypatch.setattr(photo_stats, "_save", _real_save)
    monkeypatch.setattr(photo_stats, "_cache", None)
    monkeypatch.setattr(auth, "validate_session", lambda *a, **k: "admin")
    site_settings.clear_cache()
    photo_library.gallery_list_cache.clear()
    rate_limits.selfie_request_log.clear()
    rate_limits.code_request_log.clear()
    test_client = TestClient(main.app)
    test_client.cookies.set("pb_session", auth.create_session("admin"))  # 刪除照片在提交時核對登入本身
    test_client.headers["X-CSRF-Token"] = test_client.get("/api/auth/csrf").json()["token"]
    yield test_client
    site_settings.clear_cache()
    photo_library.gallery_list_cache.clear()


def _upload(client) -> dict:
    response = client.post(f"{ADMIN}/upload-incoming", files={"file": ("a.jpg", _jpeg(), "image/jpeg")})
    assert response.status_code == 200, response.text
    return response.json()


def _template(client, name="版型") -> dict:
    img = Image.new("RGBA", (300, 400), (10, 20, 30, 255))
    ImageDraw.Draw(img).rectangle([20, 30, 219, 229], fill=(0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    response = client.post(f"{ADMIN}/templates", files={"file": (f"{name}.png", buf.getvalue(), "image/png")})
    assert response.status_code == 200, response.text
    return response.json()


def _selfie(client, template) -> dict:
    response = client.post(
        f"{CUSTOMER}/composite", data={"template_id": template["id"]},
        files=[("files", ("a.jpg", _jpeg(), "image/jpeg"))],
    )
    assert response.status_code == 200, response.text
    return response.json()


# ── 後台不依賴外部網站 ──

def test_admin_and_login_load_no_external_script(client):
    for page in ("admin.html", "login.html"):
        html = web.get_html(page)
        assert "<script src=" not in html and "jsdelivr" not in html
        assert "/*! Axios v" in html
        # 外部字型只能由腳本加入，否則字型站沒回應時會擋住整頁
        assert '<link rel="stylesheet"' not in html and "@import" not in html
    policy = client.get("/login").headers["content-security-policy"]
    assert "jsdelivr" not in policy and "unsafe-inline" not in policy


# ── 儲存空間 ──

@pytest.mark.parametrize("free, low, blocked", [
    (3 * 1024 ** 3, False, False), (1024 ** 3, True, False), (50 * 1024 ** 2, True, True),
])
def test_storage_status_levels(client, free, low, blocked):
    usage = shutil._ntuple_diskusage(10 * 1024 ** 3, 10 * 1024 ** 3 - free, free)
    with patch.object(shutil, "disk_usage", return_value=usage):
        body = client.get(f"{ADMIN}/storage-status").json()
    assert (body["low"], body["blocked"], body["free_bytes"]) == (low, blocked, free)


def test_storage_warning_level_never_hides_blocked_state(client):
    values = {"min_free_storage_bytes": 1024 ** 3, "low_storage_warning_bytes": 0}
    usage = shutil._ntuple_diskusage(10, 10, 5)
    real = app_state.setting
    fake = lambda key: values[key] if key in values else real(key)  # noqa: E731
    with patch.object(app_state, "setting", fake), patch.object(shutil, "disk_usage", return_value=usage):
        body = client.get(f"{ADMIN}/storage-status").json()
    assert body["low"] and body["blocked"]


def test_new_admin_endpoints_require_login(client, monkeypatch):
    monkeypatch.setattr(auth, "validate_session", lambda *a, **k: None)
    client.cookies.delete("pb_session")
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    assert client.get(f"{ADMIN}/storage-status").status_code == 401
    assert client.get(f"{ADMIN}/stats").status_code == 401
    assert client.post(f"{ADMIN}/stats/reset").status_code == 401
    assert client.put(f"{ADMIN}/incoming/a.jpg/gallery", json={"hidden": True}).status_code == 401


# ── 公開相簿單張隱藏 ──

def test_hidden_photo_leaves_gallery_but_can_still_be_picked_up(client):
    site_settings.save_gallery_config({"enabled": True, "watermark_text": "x"})
    keep, hide = _upload(client), _upload(client)
    route = f"{ADMIN}/incoming/{hide['filename']}/gallery"
    thumb = f"/api/gallery/thumb/{hide['filename']}"
    assert client.get(thumb).status_code == 200

    assert client.put(route, json={"hidden": True}).json()["gallery_hidden"] is True
    body = client.get("/api/gallery").json()
    assert body["photos"] == [keep["filename"]] and body["count"] == 1
    missing = client.get("/api/gallery/thumb/none.jpg")
    assert client.get(thumb).status_code == 404 and client.get(thumb).json() == missing.json()
    assert client.get(f"/api/photo/{hide['code']}").status_code == 200
    listed = {p["filename"]: p["gallery_hidden"] for p in client.get(f"{ADMIN}/incoming").json()["photos"]}
    assert listed == {keep["filename"]: False, hide["filename"]: True}

    # 重新讀檔後仍然隱藏，也可以放回
    site_settings.clear_cache()
    assert hide["filename"] not in client.get("/api/gallery").json()["photos"]
    client.put(route, json={"hidden": False})
    assert hide["filename"] in client.get("/api/gallery").json()["photos"]


def test_deleted_photo_leaves_hidden_list_and_unknown_photo_is_rejected(client):
    photo = _upload(client)
    client.put(f"{ADMIN}/incoming/{photo['filename']}/gallery", json={"hidden": True})
    client.delete(f"{ADMIN}/incoming/{photo['filename']}")
    assert json.loads(config.GALLERY_HIDDEN_FILE.read_text()) == []
    assert client.put(f"{ADMIN}/incoming/none.jpg/gallery", json={"hidden": True}).status_code == 404


def test_unreadable_hidden_list_closes_gallery_but_not_admin(client):
    site_settings.save_gallery_config({"enabled": True, "watermark_text": "x"})
    photo = _upload(client)
    config.GALLERY_HIDDEN_FILE.write_text("{broken")
    site_settings.clear_cache()
    assert client.get("/api/gallery").status_code == 503
    assert client.get(f"/api/gallery/thumb/{photo['filename']}").status_code == 503
    assert client.get(f"{ADMIN}/incoming").json()["total"] == 1
    assert client.delete(f"{ADMIN}/incoming/{photo['filename']}").status_code == 200


# ── 自拍頁設定 ──

def test_selfie_page_settings_reach_guests(client):
    _template(client)
    client.post(f"{ADMIN}/selfie-settings", json={
        "enabled": True, "kiosk_idle_seconds": 90, "privacy_notice": "  保存 30 天\n請洽櫃台 ",
    })
    body = client.get(f"{CUSTOMER}/templates").json()
    assert body["kiosk_idle_seconds"] == 90 and body["privacy_notice"] == "保存 30 天\n請洽櫃台"
    assert body["gallery_public"] is False
    site_settings.save_gallery_config({"enabled": True, "watermark_text": "x"})
    assert client.get(f"{CUSTOMER}/templates").json()["gallery_public"] is True
    # 只帶 enabled 的舊請求不會清掉其他設定
    client.post(f"{ADMIN}/selfie-settings", json={"enabled": True})
    assert client.get(f"{ADMIN}/selfie-settings").json()["kiosk_idle_seconds"] == 90


@pytest.mark.parametrize("bad", [
    {"kiosk_idle_seconds": 5}, {"kiosk_idle_seconds": 9999}, {"privacy_notice": "x" * 501},
])
def test_selfie_settings_reject_out_of_range(client, bad):
    assert client.post(f"{ADMIN}/selfie-settings", json={"enabled": True, **bad}).status_code == 422


# ── 活動統計 ──

def test_stats_count_each_photo_and_pickup_once(client):
    template = _template(client)
    client.post(f"{ADMIN}/selfie-settings", json={"enabled": True})
    selfie = _selfie(client, template)
    _selfie(client, template)
    upload = _upload(client)
    for _ in range(3):
        assert client.get(f"/api/photo/{selfie['code']}").status_code == 200
    client.get(f"/download/{upload['code']}")  # 只開頁面（例如聊天軟體的連結預覽）不算取件

    body = client.get(f"{ADMIN}/stats").json()
    assert body["totals"] == {"camera": 0, "upload": 1, "selfie": 2, "total": 3, "picked": 1}
    assert body["templates"] == [{"name": template["name"], "count": 2}]
    assert len(body["days"]) == 1 and body["days"][0]["picked"] == 1
    # 統計檔不保存取件碼
    assert selfie["code"] not in config.PHOTO_STATS_FILE.read_text()


@pytest.mark.anyio
async def test_same_photo_seen_twice_counts_once(client):
    (config.INCOMING_DIR / "cam.jpg").write_bytes(_jpeg())
    await photo_library.publish("cam.jpg")
    await photo_library.publish("cam.jpg")
    assert photo_stats.summary()["totals"]["camera"] == 1


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_stats_survive_deletion_restart_and_template_removal(client):
    template = _template(client)
    client.post(f"{ADMIN}/selfie-settings", json={"enabled": True})
    _selfie(client, template)
    photo = _upload(client)
    client.delete(f"{ADMIN}/incoming/{photo['filename']}")
    client.delete(f"{ADMIN}/templates/{template['id']}")
    photo_stats.clear_cache()
    body = client.get(f"{ADMIN}/stats").json()
    assert body["totals"]["total"] == 2
    assert body["templates"] == [{"name": template["name"], "count": 1}]
    assert photo["filename"] not in photo_stats._load()["pending"]


def test_stats_reset_is_admin_only_and_old_photos_do_not_inflate_rate(client, monkeypatch):
    photo = _upload(client)
    monkeypatch.setattr(auth, "validate_session", lambda *a, **k: "staff")
    assert client.post(f"{ADMIN}/stats/reset").status_code == 403
    monkeypatch.setattr(auth, "validate_session", lambda *a, **k: "admin")
    assert client.post(f"{ADMIN}/stats/reset").json()["totals"]["total"] == 0
    # 歸零前拍的照片之後才取件：不計入，取件率不會超過 100%
    client.get(f"/api/photo/{photo['code']}")
    assert client.get(f"{ADMIN}/stats").json()["totals"]["picked"] == 0


def test_stats_failure_never_blocks_photos(client):
    config.PHOTO_STATS_FILE.write_text("[]")
    photo_stats.clear_cache()
    with patch.object(photo_stats, "atomic_write_json", side_effect=OSError("disk full")):
        photo = _upload(client)
        assert client.get(f"/api/photo/{photo['code']}").status_code == 200
