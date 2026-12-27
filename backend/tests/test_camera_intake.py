"""相機放入的照片：不重複的檔名、WebP、不支援的格式，以及刪不掉的照片。"""

import asyncio
import io
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import (
    auth, config, lifecycle, main, photo_library, photo_stats, pickup_codes, realtime, site_settings,
)
from app.routes import reset
from mfa_helpers import operator_session, send_codes


@pytest.fixture
def incoming(tmp_path, monkeypatch):
    root = tmp_path / "storage"
    (root / "incoming").mkdir(parents=True)
    (root / "thumbs").mkdir()
    monkeypatch.setattr(config, "INCOMING_DIR", root / "incoming")
    monkeypatch.setattr(config, "THUMB_DIR", root / "thumbs")
    monkeypatch.setattr(config, "PHOTO_CODES_FILE", root / "photo_codes.json")
    monkeypatch.setattr(config, "GALLERY_HIDDEN_FILE", root / "gallery_hidden.json")
    monkeypatch.setattr(site_settings, "gallery_hidden_cache", None)
    monkeypatch.setattr(pickup_codes, "code_by_file", {})
    monkeypatch.setattr(pickup_codes, "code_to_file", {})
    realtime.photo_announcer.clear()
    photo_library.gallery_list_cache.clear()
    return root / "incoming"


@pytest.fixture
def admin():
    token = auth.create_session("staff")
    client = TestClient(main.app, cookies={config.SESSION_COOKIE_NAME: token})
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    yield client
    client.close()
    auth.destroy_session(token)


def _photo(color, fmt="JPEG") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buffer, fmt)
    return buffer.getvalue()


def _arrive(name: str) -> None:
    with patch.object(lifecycle.thumbnails, "schedule_prewarm"):
        asyncio.run(lifecycle._handle_watched_photo(name))


def test_camera_reusing_a_filename_keeps_both_photos_and_codes(incoming):
    first, second = _photo("red"), _photo("blue")
    (incoming / "IMG_0001.JPG").write_bytes(first)
    _arrive("IMG_0001.JPG")
    (incoming / "IMG_0001.JPG").write_bytes(second)
    _arrive("IMG_0001.JPG")

    assert not (incoming / "IMG_0001.JPG").exists()
    contents = {code: (incoming / name).read_bytes() for code, name in pickup_codes.code_to_file.items()}
    assert Counter(contents.values()) == Counter([first, second])
    assert all(name.endswith("_IMG_0001.jpg") or "_IMG_0001_" in name for name in pickup_codes.code_by_file)
    assert photo_stats.summary()["totals"]["camera"] == 2


def test_rename_event_of_the_new_name_does_not_count_twice(incoming):
    (incoming / "DSC1.jpg").write_bytes(_photo("red"))
    _arrive("DSC1.jpg")
    (name,) = pickup_codes.code_by_file
    code = pickup_codes.code_by_file[name]
    _arrive(name)
    assert pickup_codes.code_by_file == {name: code}
    assert photo_stats.summary()["totals"]["camera"] == 1


def test_overwritten_old_photo_loses_its_code_instead_of_showing_the_next_guest(incoming):
    """升級前就有取件碼的 IMG_0001.jpg 被相機蓋掉：舊碼失效，新照片拿新碼。"""
    old = pickup_codes.assign_code("IMG_0001.jpg")
    (incoming / "IMG_0001.jpg").write_bytes(_photo("blue"))
    _arrive("IMG_0001.jpg")
    assert old not in pickup_codes.code_to_file
    assert len(pickup_codes.code_to_file) == 1


def test_locked_file_is_retried_then_kept_under_its_camera_name(incoming, monkeypatch):
    monkeypatch.setattr(config, "INCOMING_RENAME_RETRY_SECONDS", 0)
    (incoming / "a.jpg").write_bytes(_photo("red"))
    rename, calls = Path.rename, []

    def locked(self, target):
        calls.append(target)
        if len(calls) < 3:
            raise PermissionError(13, "in use")
        return rename(self, target)

    with patch.object(Path, "rename", locked):
        _arrive("a.jpg")
    assert len(calls) == 3 and not (incoming / "a.jpg").exists()

    (incoming / "b.jpg").write_bytes(_photo("red"))
    with patch.object(Path, "rename", side_effect=PermissionError(13, "in use")):
        _arrive("b.jpg")
    assert "b.jpg" in pickup_codes.code_by_file


def test_vanished_file_gets_no_code(incoming):
    _arrive("gone.jpg")
    assert pickup_codes.code_by_file == {}


def test_photos_left_while_the_service_was_stopped_are_renamed_too(incoming):
    pickup_codes.assign_code("kept.jpg")
    for name in ("kept.jpg", "IMG_0002.jpg", "shot.webp"):
        (incoming / name).write_bytes(_photo("red"))
    photo_library.take_in_existing()
    names = set(photo_library.scan_incoming_names())
    assert names == set(pickup_codes.code_by_file) and len(names) == 3
    assert "kept.jpg" in names and "IMG_0002.jpg" not in names


def test_webp_upload_is_accepted_and_can_be_picked_up(incoming, admin):
    response = admin.post("/api/admin/upload-incoming", files={"file": ("p.webp", _photo("red", "WEBP"), "image/webp")})
    assert response.status_code == 200, response.text
    photo = admin.get(f"/api/photo/{response.json()['code']}")
    assert photo.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(photo.content)) as img:
        assert (img.format, img.size) == ("WEBP", (40, 30))


def test_unsupported_files_are_listed_with_a_reason(incoming, admin):
    for name in ("IMG_1.HEIC", "clip.MOV", "notes.txt", "x.tmp", "DSC7.ARW", "DSC8.ARW"):
        (incoming / name).write_bytes(b"x")
    (incoming / "1700000000000_DSC8.jpg").write_bytes(_photo("red"))  # RAW＋JPEG：已有可用的照片，不用提醒
    data = admin.get("/api/admin/incoming").json()["unsupported"]
    assert data["count"] == 3
    assert {(item["filename"], item["reason"]) for item in data["files"]} == {
        ("IMG_1.HEIC", "heic"), ("clip.MOV", "video"), ("DSC7.ARW", "raw"),
    }


def _locked_unlink(locked_name):
    unlink = Path.unlink

    def fake(self, missing_ok=False):
        if self.name == locked_name:
            raise PermissionError(13, "Permission denied", str(self))
        return unlink(self, missing_ok=missing_ok)
    return patch.object(Path, "unlink", fake)


def test_reset_keeps_the_code_of_a_photo_that_could_not_be_deleted(incoming):
    for name in ("a.jpg", "b.jpg", "c.jpg", "raw.heic"):
        (incoming / name).write_bytes(b"x")
        if name.endswith("jpg"):
            pickup_codes.assign_code(name)
    pickup_codes.assign_code("already-gone.jpg")
    with _locked_unlink("b.jpg"), pytest.raises(ValueError, match="b.jpg.*Permission denied") as failure:
        reset._reset_photos()
    assert str(incoming) not in str(failure.value)
    assert [path.name for path in incoming.iterdir()] == ["b.jpg"]
    assert list(pickup_codes.code_by_file) == ["b.jpg"]
    assert reset._reset_photos() == "已刪除 1 張"
    assert pickup_codes.code_by_file == {}


def test_reset_deletes_only_the_chosen_copies_and_reports_the_rest(incoming, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path / "storage")
    for name in ("one", "two"):
        copy = tmp_path / f".storage-pre-restore-{name}"
        copy.mkdir()
        (copy / "guest.jpg").write_bytes(b"12345")
    monkeypatch.setattr(reset, "_RESET_STEPS", (("incoming_photos", reset._reset_photos),))
    token = operator_session()
    client = send_codes(TestClient(main.app, cookies={config.SESSION_COOKIE_NAME: token}))
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    with patch.object(reset.web, "confirm_password", new=_accept):
        body = client.post("/api/admin/reset", json={
            "password": "x", "delete_previous": [".storage-pre-restore-one", "../storage"],
        }).json()
    client.close()
    auth.destroy_session(token)
    assert body["failed"] == ["pre_restore"]  # 名稱無效的那一項要回報，不能當成功
    assert not (tmp_path / ".storage-pre-restore-one").exists()
    assert [(item["name"], item["total_bytes"]) for item in body["remaining_previous"]] == [(".storage-pre-restore-two", 5)]
    assert (tmp_path / "storage").is_dir()


async def _accept(username, password):
    return None
