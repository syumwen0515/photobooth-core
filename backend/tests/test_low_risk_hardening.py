"""日誌遮蔽、上傳內容檢查、錯誤訊息與本機判斷。"""

import errno
import io
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import app_state, auth, config, errors, line_bot, photo_library, photo_metadata, web
from app.log_store import RedactingFormatter, Redactor, redact_handlers
from app.main import app
from app.origins import normalize_origin
from app.services import composite_service, template_service

BACKEND = Path(__file__).resolve().parents[1]
LINE_USER = "U" + "0123456789abcdef" * 2


def image_bytes(fmt, size=(40, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, (90, 120, 150)).save(buf, fmt)
    return buf.getvalue()


@pytest.fixture
def admin(tmp_path, monkeypatch):
    for name in ("INCOMING_DIR", "BG_DIR", "FONTS_DIR", "THUMB_DIR"):
        (tmp_path / name).mkdir()
        monkeypatch.setattr(config, name, tmp_path / name)
    monkeypatch.setattr(config, "FONTS_META_FILE", tmp_path / "fonts_meta.json")
    monkeypatch.setattr(web, "require_auth", lambda _session: "admin")
    monkeypatch.setattr(auth, "validate_session", lambda *_a, **_k: "admin")
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False)
    client.cookies.set(config.SESSION_COOKIE_NAME, "test-session")
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    return client


# ── 日誌 ─────────────────────────────────────────────────

def test_line_reply_log_has_no_user_id_or_pickup_url(monkeypatch, caplog):
    sent = []

    class Api:
        def __init__(self, _client): pass
        def reply_message(self, request, **_kwargs): sent.append(request)

    class Client:
        def __init__(self, _config): pass
        def __enter__(self): return self
        def __exit__(self, *_a): return False

    monkeypatch.setattr(line_bot, "ApiClient", Client)
    monkeypatch.setattr(line_bot, "MessagingApi", Api)
    monkeypatch.setattr(line_bot, "_code_lookup", lambda _code: "a.jpg")
    monkeypatch.setattr(line_bot, "_get_base_url", lambda: "https://photo.example.com")
    event = SimpleNamespace(
        source=SimpleNamespace(user_id=LINE_USER), message=SimpleNamespace(text="abc234"), reply_token="r",
    )
    with caplog.at_level(logging.INFO):
        line_bot._on_message(event)
    assert "/download/ABC234" in sent[0].messages[0].text  # 客人仍收到連結
    assert "a.jpg" in caplog.text
    assert LINE_USER not in caplog.text and "ABC234" not in caplog.text


def test_redactor_masks_line_user_ids_in_old_logs():
    text = app_state.log_redactor.redact(f"✓ LINE 傳送取件連結: a.jpg → {LINE_USER} [https://x.tw/download/ABC234]")
    assert LINE_USER not in text and "ABC234" not in text and "a.jpg" in text


def test_console_output_is_redacted_including_access_log():
    stream = io.StringIO()
    target = logging.Logger("console-test")
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    target.addHandler(handler)
    redact_handlers([target], app_state.log_redactor)
    redact_handlers([target], app_state.log_redactor)  # 重複套用不會多包一層
    assert not isinstance(handler.formatter._inner, RedactingFormatter)
    target.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", "/api/photo/ABC234?x=1", "1.1", 200)
    assert "ABC234" not in stream.getvalue()
    assert '"GET /api/photo/***?x=1 HTTP/1.1" 200' in stream.getvalue()


def test_console_redaction_failure_never_prints_the_original():
    class Broken(Redactor):
        def redact(self, text):
            raise RuntimeError("x")

    record = logging.LogRecord("t", logging.INFO, "f", 1, "secret-value", (), None)
    assert "secret-value" not in RedactingFormatter(None, Broken()).format(record)


def test_uvicorn_console_is_redacted_when_the_app_is_loaded():
    """依 start.sh 的順序：uvicorn 先設定自己的 logger，之後才載入 app。"""
    code = (
        "import logging, uvicorn\n"
        "c = uvicorn.Config('app.main:app'); c.load()\n"
        "logging.getLogger('uvicorn.access').info('%s - \"%s %s HTTP/%s\" %d', '1.2.3.4:5', 'GET', '/download/ABC234', '1.1', 200)\n"
    )
    env = {**os.environ, "LOG_FILE_ENABLED": "false", "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env, capture_output=True, timeout=60)
    output = (result.stdout + result.stderr).decode("utf-8", "replace")
    assert result.returncode == 0, output
    assert "/download/***" in output and "ABC234" not in output


# ── 圖片格式與像素 ──────────────────────────────────────────

@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "MPO"])
def test_composite_accepts_common_formats(fmt):
    data = image_bytes(fmt)
    assert composite_service.photo_pixels(data) == 1200
    assert composite_service.decode_photo(data, cover=(20, 20)).mode == "RGB"


@pytest.mark.parametrize("fmt", ["TIFF", "BMP", "PPM", "PCX", "GIF", "ICO", "TGA"])
def test_composite_rejects_uncommon_formats(fmt):
    data = image_bytes(fmt)
    with pytest.raises(ValueError):
        composite_service.photo_pixels(data)
    with pytest.raises(ValueError):
        composite_service.decode_photo(data)


def test_template_must_be_png():
    with pytest.raises(ValueError):
        template_service.open_template(image_bytes("TIFF"))


def test_admin_photo_upload_checks_real_format_and_pixels(admin, monkeypatch):
    def upload(content):
        return admin.post("/api/admin/upload-incoming", files={"file": ("a.jpg", content, "image/jpeg")})

    assert upload(image_bytes("TIFF")).status_code == 400
    assert upload(b"not an image").status_code == 400
    monkeypatch.setattr(photo_metadata, "MAX_UPLOAD_JPEG_PIXELS", 1000)
    response = upload(image_bytes("JPEG"))
    assert response.status_code == 400 and "像素過大" in response.json()["detail"]
    assert not list(config.INCOMING_DIR.iterdir())


def test_background_upload_limits_pixels_and_format(admin, monkeypatch):
    def upload(content):
        return admin.post("/api/admin/upload-bg", files={"file": ("bg.png", content, "image/png")})

    assert upload(image_bytes("BMP")).status_code == 400
    assert upload(image_bytes("JPEG", (4000, 3000))).status_code == 200
    with Image.open(config.BG_DIR / "bg.jpg") as img:
        assert img.size == (1920, 1440)
    monkeypatch.setattr(photo_metadata, "MAX_UPLOAD_FULL_DECODE_PIXELS", 1000)
    assert upload(image_bytes("PNG")).status_code == 400


def test_font_upload_checks_signature(admin):
    def upload(name, content):
        return admin.post("/api/admin/fonts", files=[("files", (name, content, "font/ttf"))]).json()

    result = upload("evil.ttf", b"<html><script>")
    assert not result["uploaded"] and "有效的字型" in result["errors"][0]["error"]
    assert not list(config.FONTS_DIR.iterdir())
    assert upload("a.woff2", b"wOFF....")["errors"]
    assert upload("a.ttf", b"\x00\x01\x00\x00rest")["uploaded"]
    assert upload("b.otf", b"OTTOrest")["uploaded"]
    assert upload("c.woff2", b"wOF2rest")["uploaded"]


# ── 錯誤訊息 ─────────────────────────────────────────────

def test_public_error_hides_paths():
    path = "/srv/photobooth/storage/a.jpg"
    assert errors.public_error(OSError(errno.ENOSPC, "No space left on device", path)) == "No space left on device"
    assert path not in errors.public_error(shutil.Error([(path, path, "x")]))
    assert errors.public_error(RuntimeError(path)) == errors.INTERNAL_ERROR
    assert errors.public_error(ValueError("備份格式錯誤")) == "備份格式錯誤"


def test_photo_list_error_does_not_leak_path(admin, monkeypatch):
    monkeypatch.setattr(config, "INCOMING_DIR", config.INCOMING_DIR / "missing")
    response = admin.get("/api/admin/incoming")
    assert response.status_code == 500
    assert "missing" not in response.text


def test_delete_error_does_not_leak_path(admin):
    _, failures = photo_library.delete_photos([config.INCOMING_DIR / "gone.jpg"])
    assert len(failures) == 1 and str(config.INCOMING_DIR) not in failures[0]


# ── 本機判斷與跨來源 ────────────────────────────────────────

def test_open_folder_only_for_direct_local_requests(admin, monkeypatch):
    opened = []
    monkeypatch.setattr(subprocess, "Popen", lambda args: opened.append(args))
    route = "/api/admin/open-incoming-folder"
    assert admin.post(route, headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 403
    # 代理沒有加轉送標頭時，網址主機仍是對外網域
    assert admin.post(route, headers={"Host": "photo.example.com"}).status_code == 403
    assert not opened
    response = admin.post(route)
    assert response.status_code == 200 and str(config.INCOMING_DIR) not in response.text
    assert len(opened) == 1


@pytest.mark.parametrize("value", ["*", "https://*.example.com", "photo.example.com", "https://a.tw/path", "https://a.tw:x"])
def test_origin_rejects_wildcards_and_partial_values(value):
    with pytest.raises(ValueError):
        normalize_origin(value)


@pytest.mark.parametrize("value,ok", [("*", False), ("https://A.example.com/, http://b.tw:8080", True)])
def test_cors_environment_is_validated_at_startup(value, ok):
    result = subprocess.run(
        [sys.executable, "-c", "from app import config; print(config.CORS_ORIGINS)"], cwd=BACKEND,
        env={**os.environ, "CORS_ORIGINS": value, "PYTHONIOENCODING": "utf-8"}, capture_output=True, timeout=60,
    )
    assert (result.returncode == 0) is ok
    if ok:
        assert b"['https://a.example.com', 'http://b.tw:8080']" in result.stdout
    else:
        assert b"CORS_ORIGINS" in result.stderr
