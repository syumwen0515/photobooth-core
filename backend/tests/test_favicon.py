import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import auth, config, main


@pytest.fixture
def admin_client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FAVICON_FILE", tmp_path / "favicon.ico")
    token = auth.create_session("staff")
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    csrf_token = client.get("/api/auth/csrf").json()["token"]
    yield client, {"X-CSRF-Token": csrf_token}
    client.close()
    auth.destroy_session(token)


def _icon_bytes(color=(100, 150, 200, 255)):
    image = Image.new("RGBA", (32, 32), color)
    buffer = io.BytesIO()
    image.save(buffer, format="ICO", sizes=[(16, 16), (32, 32)])
    return buffer.getvalue()


def test_favicon_is_served_after_upload_and_returns_204_after_removal(admin_client):
    client, headers = admin_client
    favicon = _icon_bytes()

    assert client.get("/favicon.ico").status_code == 204
    uploaded = client.post(
        "/api/admin/favicon",
        files={"file": ("custom.ico", favicon, "image/x-icon")},
        headers=headers,
    )
    assert uploaded.status_code == 200
    first_status = client.get("/api/admin/favicon-status").json()
    assert first_status["exists"] is True and first_status["version"]

    replacement = _icon_bytes((200, 100, 150, 255))
    replaced = client.post(
        "/api/admin/favicon",
        files={"file": ("replacement.ico", replacement, "image/x-icon")},
        headers=headers,
    )
    assert replaced.status_code == 200

    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.content == replacement
    assert response.headers["content-type"] == "image/x-icon"
    assert response.headers["cache-control"] == "no-cache"
    assert client.get("/api/admin/favicon-status").json()["version"] != first_status["version"]
    revalidated = client.get("/favicon.ico", headers={"If-None-Match": response.headers["etag"]})
    assert revalidated.status_code == 304
    assert revalidated.content == b""

    removed = client.delete("/api/admin/favicon", headers=headers)
    assert removed.status_code == 200
    assert client.get("/api/admin/favicon-status").json() == {"exists": False, "version": None}
    assert client.get("/favicon.ico").status_code == 204


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("icon.png", _icon_bytes()),
        ("invalid.ico", b"not an icon"),
    ],
)
def test_favicon_upload_rejects_wrong_extension_or_invalid_icon(admin_client, filename, content):
    client, headers = admin_client
    response = client.post(
        "/api/admin/favicon",
        files={"file": (filename, content, "image/x-icon")},
        headers=headers,
    )

    assert response.status_code == 400
    assert not config.FAVICON_FILE.exists()


def test_favicon_upload_requires_authentication():
    client = TestClient(main.app)
    csrf_token = client.get("/api/auth/csrf").json()["token"]
    response = client.post(
        "/api/admin/favicon",
        files={"file": ("custom.ico", _icon_bytes(), "image/x-icon")},
        headers={"X-CSRF-Token": csrf_token},
    )
    client.close()

    assert response.status_code == 401


def test_favicon_upload_enforces_file_size_limit(admin_client, monkeypatch):
    client, headers = admin_client
    monkeypatch.setattr(config, "MAX_FAVICON_SIZE_BYTES", 16)
    response = client.post(
        "/api/admin/favicon",
        files={"file": ("custom.ico", _icon_bytes(), "image/x-icon")},
        headers=headers,
    )

    assert response.status_code == 413
