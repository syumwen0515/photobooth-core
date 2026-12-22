"""後台圖片與頁面的 HTTP 快取：私人照片只進瀏覽器私人快取、未變更回 304、登出清快取。"""
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import auth, config, main


@pytest.fixture
def admin_client():
    token = auth.create_session("staff")
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    yield client
    client.close()
    auth.destroy_session(token)


@pytest.fixture
def photo(tmp_path, monkeypatch):
    incoming, thumbs = tmp_path / "incoming", tmp_path / "thumbs"
    incoming.mkdir()
    thumbs.mkdir()
    Image.new("RGB", (1200, 900), "gray").save(incoming / "cache.jpg")
    monkeypatch.setattr(config, "INCOMING_DIR", incoming)
    monkeypatch.setattr(config, "THUMB_DIR", thumbs)
    return "cache.jpg"


def test_admin_thumbnail_is_private_and_revalidates_with_304(admin_client, photo):
    url = f"/api/admin/incoming/thumb/{photo}"
    first = admin_client.get(url, headers={"Accept": "image/webp"})
    assert first.status_code == 200
    assert first.headers["cache-control"] == config.THUMB_CACHE_CONTROL
    assert first.headers["cache-control"].startswith("private")
    assert "Accept" in first.headers["vary"]

    again = admin_client.get(url, headers={"Accept": "image/webp", "If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == first.headers["etag"]
    assert again.headers["cache-control"] == config.THUMB_CACHE_CONTROL

    stale = admin_client.get(url, headers={"Accept": "image/webp", "If-None-Match": '"other"'})
    assert stale.status_code == 200 and stale.content == first.content


def test_thumbnail_still_requires_login(photo):
    client = TestClient(main.app)
    response = client.get(f"/api/admin/incoming/thumb/{photo}", headers={"If-None-Match": "*"})
    assert response.status_code == 401


def test_original_photo_is_private_no_cache(admin_client):
    path = config.INCOMING_DIR / "cache_original_test.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 30), "gray").save(path)
    try:
        url = f"{config.STATIC_INCOMING_ROUTE}/{path.name}"
        first = admin_client.get(url)
        assert first.status_code == 200
        assert first.headers["cache-control"] == "private, no-cache"
        again = admin_client.get(url, headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304
        assert again.headers["cache-control"] == "private, no-cache"
    finally:
        path.unlink()


def test_admin_page_and_api_are_not_stored_and_compressed(admin_client):
    page = admin_client.get("/admin", headers={"Accept-Encoding": "gzip"})
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in page.headers["vary"]

    api = admin_client.get("/api/admin/bg-status")
    assert api.headers["cache-control"] == "no-store"
    assert set(api.json()) == {"exists", "url", "version"}


def test_images_are_not_gzipped(admin_client, photo):
    response = admin_client.get(
        f"/api/admin/incoming/thumb/{photo}",
        headers={"Accept": "image/jpeg", "Accept-Encoding": "gzip"},
    )
    assert response.status_code == 200
    assert "content-encoding" not in response.headers


def test_logout_clears_browser_cache():
    token = auth.create_session("staff")
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    csrf = client.get("/api/auth/csrf").json()["token"]
    response = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    assert response.headers["clear-site-data"] == '"cache"'
    assert response.headers["cache-control"] == "no-store"


def test_background_status_version_changes_when_file_changes(admin_client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BG_DIR", tmp_path)
    assert admin_client.get("/api/admin/bg-status").json() == {"exists": False, "url": None, "version": None}
    (tmp_path / "bg.jpg").write_bytes(b"one")
    first = admin_client.get("/api/admin/bg-status").json()
    assert first["exists"] and first["version"]
    assert admin_client.get("/api/admin/bg-status").json()["version"] == first["version"]
    (tmp_path / "bg.jpg").write_bytes(b"second")
    assert admin_client.get("/api/admin/bg-status").json()["version"] != first["version"]
