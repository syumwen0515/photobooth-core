"""取件碼一次寫入、沒有原圖的縮圖、不完整的照片，以及儲存前的檢查。"""

import asyncio
import io
import os
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import (
    auth, config, lifecycle, main, photo_library, photo_metadata, photo_stats, pickup_codes, realtime,
    template_store, thumbnails,
)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    for name, folder in (("INCOMING_DIR", "incoming"), ("THUMB_DIR", "thumbs"), ("FONTS_DIR", "fonts")):
        (tmp_path / folder).mkdir()
        monkeypatch.setattr(config, name, tmp_path / folder)
    monkeypatch.setattr(config, "PHOTO_CODES_FILE", tmp_path / "photo_codes.json")
    monkeypatch.setattr(config, "FONTS_META_FILE", tmp_path / "fonts_meta.json")
    monkeypatch.setattr(config, "INCOMING_READ_RETRY_SECONDS", 0)
    monkeypatch.setattr(pickup_codes, "code_by_file", {})
    monkeypatch.setattr(pickup_codes, "code_to_file", {})
    monkeypatch.setattr(template_store, "templates_cache", {})
    realtime.photo_announcer.clear()
    return tmp_path


@pytest.fixture
def admin():
    token = auth.create_session("admin")
    client = TestClient(main.app, cookies={config.SESSION_COOKIE_NAME: token})
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    yield client
    client.close()
    auth.destroy_session(token)


def _photo(fmt="JPEG", size=(400, 300)):
    buffer = io.BytesIO()
    Image.effect_noise(size, 80).convert("RGB").save(buffer, fmt)
    return buffer.getvalue()


def test_missing_codes_are_written_once(storage, monkeypatch):
    saves, stats = [], []
    monkeypatch.setattr(pickup_codes, "atomic_write_json", lambda *args, **kwargs: saves.append(1))
    monkeypatch.setattr(photo_stats, "_save", lambda: stats.append(1))
    photo = _photo(size=(40, 30))
    for i in range(30):
        (config.INCOMING_DIR / f"IMG_{i}.jpg").write_bytes(photo)
    photo_library.take_in_existing()
    assert (len(pickup_codes.code_by_file), len(pickup_codes.code_to_file)) == (30, 30)
    assert (len(saves), len(stats)) == (1, 1)
    assert photo_stats.summary()["totals"]["camera"] == 30


def test_failed_write_leaves_no_codes_behind(storage, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pickup_codes, "atomic_write_json", fail)
    with pytest.raises(OSError):
        pickup_codes.assign_codes(["a.jpg", "b.jpg"])
    assert pickup_codes.code_by_file == {} and pickup_codes.code_to_file == {}


def test_only_thumbnails_without_a_source_are_removed(storage, monkeypatch):
    (config.INCOMING_DIR / "照片.jpg").write_bytes(b"x")
    monkeypatch.setattr(template_store, "templates_cache", {"tpl_1": {"name": "a", "slots": []}})
    keep = ["照片.jpg.thumb.webp", "照片.jpg.thumb.jpg", thumbnails.pub_thumb_path("照片.jpg").name,
            "tpl_1.webp", config.WM_FONT_MARKER_NAME, "new.tmp"]
    remove = ["gone.jpg.thumb.webp", thumbnails.pub_thumb_path("gone.jpg", config.JPEG_FORMAT).name, "tpl_2.webp", "old.tmp"]
    for name in keep + remove:
        (config.THUMB_DIR / name).write_bytes(b"x")
    os.utime(config.THUMB_DIR / "old.tmp", (time.time() - 7200,) * 2)
    assert thumbnails.remove_orphans() == len(remove)
    assert sorted(path.name for path in config.THUMB_DIR.iterdir()) == sorted(keep)


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_incomplete_photos_are_refused(fmt):
    content = _photo(fmt)
    photo_metadata.validate_photo(content)
    with pytest.raises(ValueError):
        photo_metadata.validate_photo(content[:len(content) * 2 // 3])


def _arrive(name):
    with patch.object(lifecycle.thumbnails, "schedule_prewarm"):
        asyncio.run(lifecycle._handle_watched_photo(name))


def test_incomplete_camera_photo_gets_no_code_and_can_be_sent_again(storage):
    content = _photo()
    (config.INCOMING_DIR / "IMG_1.jpg").write_bytes(content[:len(content) // 2])
    _arrive("IMG_1.jpg")
    assert pickup_codes.code_by_file == {}
    assert photo_library.scan_unsupported() == [{"filename": "IMG_1.incomplete", "reason": "incomplete"}]
    (config.INCOMING_DIR / "IMG_1.jpg").write_bytes(content)
    _arrive("IMG_1.jpg")
    assert len(pickup_codes.code_by_file) == 1
    assert photo_library.scan_unsupported() == []


def test_camera_photo_still_being_written_is_read_again(storage):
    path = config.INCOMING_DIR / "IMG_2.jpg"
    content = _photo()
    path.write_bytes(content[:len(content) // 2])
    real, calls = photo_metadata.validate_photo, []

    def validate(data):
        calls.append(1)
        try:
            real(data)
        finally:
            path.write_bytes(content)  # 第一次讀完後，相機把剩下的傳完

    with patch.object(photo_metadata, "validate_photo", validate):
        _arrive("IMG_2.jpg")
    assert len(calls) == 2 and len(pickup_codes.code_by_file) == 1


def test_font_with_the_same_name_in_another_format_is_refused(storage, admin):
    def upload(name, content):
        return admin.post("/api/admin/fonts", files=[("files", (name, content, "font/ttf"))]).json()

    assert upload("Party.ttf", b"\x00\x01\x00\x00one")["uploaded"]
    result = upload("party.woff2", b"wOF2two")
    assert not result["uploaded"] and "Party.ttf" in result["errors"][0]["error"]
    assert [path.name for path in config.FONTS_DIR.iterdir()] == ["Party.ttf"]
    assert upload("Party.ttf", b"\x00\x01\x00\x00new")["uploaded"]  # 同一個檔案可以更新
    assert (config.FONTS_DIR / "Party.ttf").read_bytes().endswith(b"new")


def test_reminder_cannot_come_after_selfies_are_paused(storage, admin, tmp_path):
    from app import app_state
    from app.runtime_settings import RuntimeSettings

    settings = RuntimeSettings(config.SYSTEM_SETTING_SPECS, tmp_path / "system_settings.json", environ={})
    with patch.object(app_state, "runtime_settings", settings):
        refused = admin.put(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, json={"values": {"min_free_storage_bytes": 3 * 1024 ** 3}})
        assert refused.status_code == 400 and "磁碟空間提醒值" in refused.json()["detail"]
        both = {"min_free_storage_bytes": 3 * 1024 ** 3, "low_storage_warning_bytes": 4 * 1024 ** 3}
        assert admin.put(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, json={"values": both}).status_code == 200


def test_public_health_check_does_not_show_free_space():
    body = TestClient(main.app).get("/health/ready").json()
    assert set(body) == {"status", "checks"} and "storage_space" in body["checks"]


def test_api_documentation_pages_are_gone(monkeypatch):
    client = TestClient(main.app)
    assert [client.get(path).status_code for path in ("/api/docs", "/api/redoc", "/api/openapi.json")] == [404] * 3
