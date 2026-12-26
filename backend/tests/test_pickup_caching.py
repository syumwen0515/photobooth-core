"""取件的 HTTP 快取：取件頁、原圖與所有錯誤回應不得保存；縮圖刻意保留私人快取。"""
import time
from collections import defaultdict

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import app_state, config, main, photo_metadata, photo_stats, pickup_codes, rate_limits, scan_guard, thumbnails

CODE = "ABCDEF"
WRONG = "ZZZZZZ"


@pytest.fixture
def photo(tmp_path, monkeypatch):
    incoming, thumbs = tmp_path / "incoming", tmp_path / "thumbs"
    incoming.mkdir()
    thumbs.mkdir()
    path = incoming / "guest.jpg"
    Image.new("RGB", (640, 480), "gray").save(path)
    monkeypatch.setattr(config, "INCOMING_DIR", incoming)
    monkeypatch.setattr(config, "THUMB_DIR", thumbs)
    monkeypatch.setattr(pickup_codes, "code_to_file", {CODE: path.name})
    monkeypatch.setattr(pickup_codes, "_pickup_fail_log", {})
    monkeypatch.setattr(pickup_codes, "_pickup_blocked_until", {})
    monkeypatch.setattr(rate_limits, "code_request_log", defaultdict(list))
    return path


@pytest.fixture
def picked(monkeypatch):
    names = []
    monkeypatch.setattr(photo_stats, "record_pickup", names.append)
    return names


@pytest.fixture
def guest(photo, picked):
    client = TestClient(main.app)
    yield client
    client.close()


def assert_not_stored(response, status):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "private, no-store, max-age=0"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["expires"] == "0"


@pytest.mark.parametrize("query, disposition, counted", [
    ("", "inline", True),
    ("?dl=1", "attachment", True),
    ("?dl=1&prefetch=1", "attachment", False),
])
def test_original_photo_is_not_stored(guest, photo, picked, query, disposition, counted):
    response = guest.get(f"/api/photo/{CODE}{query}")
    assert_not_stored(response, 200)
    # 只加快取標頭，照片內容、下載方式與取件統計不變
    assert response.content == b"".join(photo_metadata.plan_clean_photo(photo).iter_bytes())
    assert response.headers["content-length"] == str(len(response.content))
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["content-disposition"].startswith(disposition)
    assert picked == ([photo.name] if counted else [])


def test_download_page_is_not_stored(guest):
    response = guest.get(f"/download/{CODE}")
    assert_not_stored(response, 200)
    assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("url", ["/download/{}", "/api/photo/{}", "/api/photo/{}/thumb"])
def test_wrong_code_and_deleted_photo_are_not_stored(guest, photo, url):
    assert_not_stored(guest.get(url.format(WRONG)), 404)
    photo.unlink()
    assert_not_stored(guest.get(url.format(CODE)), 404)


@pytest.mark.parametrize("url", ["/download/{}", "/api/photo/{}", "/api/photo/{}/thumb"])
def test_rate_limited_and_paused_responses_are_not_stored(guest, monkeypatch, url):
    with monkeypatch.context() as patched:
        patched.setattr(rate_limits, "check_code_rate_limit", lambda ip: False)
        busy = guest.get(url.format(CODE))
    assert_not_stored(busy, 429)
    assert busy.headers[config.RATE_LIMIT_REASON_HEADER] == config.RATE_LIMIT_REASON_BUSY

    monkeypatch.setattr(pickup_codes, "_pickup_block_remaining", lambda ip, now: 60)
    paused = guest.get(url.format(CODE))
    assert_not_stored(paused, 429)
    assert paused.headers["retry-after"] == "60"


def test_damaged_photo_and_failed_thumbnail_are_not_stored(guest, monkeypatch):
    def fail(*_args):
        raise ValueError("damaged")

    monkeypatch.setattr(photo_metadata, "plan_clean_photo", fail)
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fail)
    assert_not_stored(guest.get(f"/api/photo/{CODE}"), 422)
    assert_not_stored(guest.get(f"/api/photo/{CODE}/thumb"), 500)


def test_maintenance_responses_are_not_stored(guest, monkeypatch):
    monkeypatch.setattr(app_state, "maintenance_active", True)
    assert_not_stored(guest.get(f"/download/{CODE}"), 503)
    assert_not_stored(guest.get(f"/api/photo/{CODE}"), 503)


def test_scan_block_response_is_not_stored(guest, monkeypatch):
    monkeypatch.setattr(scan_guard, "_scan_blocked_until", defaultdict(lambda: time.monotonic() + 60))
    monkeypatch.setattr(scan_guard, "scan_is_blocked", lambda ip, now: True)
    response = guest.get(f"/download/{CODE}")
    assert response.status_code == 429
    assert "no-store" in response.headers["cache-control"]


def test_thumbnail_keeps_private_browser_cache(guest):
    """縮圖刻意保留一天的私人快取，取捨寫在 docs/security.md。"""
    url = f"/api/photo/{CODE}/thumb"
    first = guest.get(url, headers={"Accept": "image/webp"})
    assert first.status_code == 200
    assert first.headers["cache-control"] == "private, max-age=86400"
    assert "pragma" not in first.headers and "expires" not in first.headers

    again = guest.get(url, headers={"Accept": "image/webp", "If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["cache-control"] == "private, max-age=86400"


@pytest.mark.parametrize("url", ["/", "/pickup", "/robots.txt", "/api/gallery"])
def test_other_public_responses_are_unaffected(guest, url):
    response = guest.get(url)
    assert response.status_code == 200
    assert "no-store" not in response.headers.get("cache-control", "")
    assert "pragma" not in response.headers
