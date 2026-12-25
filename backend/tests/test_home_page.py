"""公開相簿的分批與次數限制、公告版本、登入頁導向。"""

import os
import time
from collections import defaultdict

import pytest
from fastapi.testclient import TestClient

from app import app_state, config, main, photo_library, rate_limits, site_settings


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(rate_limits, "gallery_request_log", defaultdict(list))
    return TestClient(main.app)


@pytest.fixture
def photos(tmp_path, monkeypatch):
    now = time.time()
    for index in range(5):
        path = tmp_path / f"{index}.jpg"
        path.write_bytes(b"x")
        os.utime(path, (now - index, now - index))
    monkeypatch.setattr(config, "INCOMING_DIR", tmp_path)
    monkeypatch.setattr(photo_library, "gallery_list_cache", [])
    monkeypatch.setattr(site_settings, "load_gallery_config", lambda: {"enabled": True, "watermark_text": "x"})
    monkeypatch.setattr(site_settings, "load_gallery_hidden", lambda: {"1.jpg"})


def test_gallery_returns_one_batch_with_the_total(client, photos):
    first = client.get("/api/gallery?limit=2").json()
    assert (first["photos"], first["count"]) == (["0.jpg", "2.jpg"], 4)
    assert client.get("/api/gallery?limit=2&offset=2").json()["photos"] == ["3.jpg", "4.jpg"]
    assert client.get("/api/gallery?offset=9").json()["photos"] == []
    assert client.get(f"/api/gallery?limit={config.GALLERY_PAGE_MAX + 1}").status_code == 422


def test_gallery_list_is_rate_limited(client, monkeypatch):
    setting = app_state.setting
    monkeypatch.setattr(app_state, "setting", lambda key: 2 if key == "public_rate_limit" else setting(key))
    assert [client.get("/api/gallery").status_code for _ in range(3)] == [200, 200, 429]


def test_announcement_version_changes_with_the_content(client, monkeypatch):
    def version(content):
        monkeypatch.setattr(site_settings, "load_announcement_config", lambda: {"enabled": True, "content": content})
        return client.get("/api/announcement").json()["version"]

    assert version("晚上九點結束") == version("晚上九點結束") != version("晚上八點結束")


def test_admin_redirect_says_why_only_after_a_previous_login(client):
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/login"
    client.cookies.set(config.SESSION_COOKIE_NAME, "gone")
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/login?reason=expired"
