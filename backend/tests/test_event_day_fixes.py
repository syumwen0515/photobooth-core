"""活動現場相關的回歸測試：共用網路、漏照片、重複計數、上傳檢查、日誌與重置。"""
import asyncio
import io
import re
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import (
    app_state, auth, backup, config, connection_settings, line_bot, main, middleware, ngrok_manager,
    photo_library, pickup_codes, rate_limits, realtime, scan_guard, step_up, thumbnails, web,
)
from app.log_store import Redactor
from app.photo_events import PhotoAnnouncer

REPO = Path(__file__).resolve().parents[2]
STORAGE_DIR = config.STORAGE_DIR
ADMIN = config.API_ADMIN_PREFIX


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in ("incoming", "thumbs", "templates", "fonts", "bg"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(config, "INCOMING_DIR", tmp_path / "incoming")
    monkeypatch.setattr(config, "THUMB_DIR", tmp_path / "thumbs")
    monkeypatch.setattr(config, "PHOTO_CODES_FILE", tmp_path / "codes.json")
    monkeypatch.setattr(config, "TRUSTED_PROXY_IPS", set())
    monkeypatch.setattr(pickup_codes, "code_by_file", {})
    monkeypatch.setattr(pickup_codes, "code_to_file", {})
    for log in ("code_request_log", "template_request_log", "login_request_log"):
        monkeypatch.setattr(rate_limits, log, defaultdict(list))
    realtime.photo_announcer.clear()
    scan_guard._scan_request_log.clear()
    scan_guard._scan_blocked_until.clear()
    monkeypatch.setattr(auth, "validate_session", lambda token, touch=True: "admin")
    monkeypatch.setattr(auth, "session_identity", lambda token: auth.Identity("admin", "id", 1))
    with patch.dict(app_state.runtime_settings._values, {"min_free_storage_bytes": 0}):
        client = TestClient(main.app)
        client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
        yield client


@pytest.fixture
def broadcasts(monkeypatch):
    sent = []

    async def broadcast(message):
        sent.append(message)

    monkeypatch.setattr(realtime.photo_announcer, "_broadcast", broadcast)
    return sent


def _upload(client, content, name="photo.jpg"):
    return client.post(f"{ADMIN}/upload-incoming", files={"file": (name, content, "image/jpeg")})


# ── 同一個場地網路 ──

def test_many_guests_on_one_network_can_pick_up(client):
    (config.INCOMING_DIR / "a.jpg").write_bytes(_jpeg())
    pickup_codes.code_to_file["ABCDEF"] = "a.jpg"
    for _ in range(40):  # 每位客人：查詢、下載頁、縮圖、下載
        assert client.post("/api/pickup", json={"code": "ABCDEF"}).status_code == 200
        assert client.get("/download/ABCDEF").status_code == 200
        assert client.get("/api/photo/ABCDEF/thumb").status_code == 200
        assert client.get("/api/photo/ABCDEF?dl=1").status_code == 200


def test_templates_do_not_use_up_the_pickup_allowance():
    with patch.dict(app_state.runtime_settings._values, {"public_rate_limit": 2}), \
            patch.object(rate_limits, "code_request_log", defaultdict(list)), \
            patch.object(rate_limits, "template_request_log", defaultdict(list)):
        assert [rate_limits.check_template_rate_limit("192.0.2.1") for _ in range(3)] == [True, True, False]
        assert [rate_limits.check_code_rate_limit("192.0.2.1") for _ in range(3)] == [True, True, False]


# ── 每張照片只通知一次 ──

def test_route_and_watcher_announce_a_photo_once():
    sent = []

    async def broadcast(message):
        sent.append(message)

    async def exercise():
        announcer = PhotoAnnouncer(broadcast)
        assert await announcer.announce("a.jpg", "AAAAAA")
        assert not await announcer.announce("a.jpg", "AAAAAA")
        announcer.forget("a.jpg")  # 刪除後重新放入同名檔案是新照片
        assert await announcer.announce("a.jpg", "BBBBBB")
        expired = PhotoAnnouncer(broadcast, dedup_seconds=0)
        assert await expired.announce("a.jpg", None)
        assert await expired.announce("a.jpg", None)

    asyncio.run(exercise())
    assert [m["code"] for m in sent] == ["AAAAAA", "BBBBBB", None, None]


def test_dedup_outlasts_the_wait_for_slow_writes():
    assert config.PHOTO_ANNOUNCE_DEDUP_SECONDS > config.WATCHER_STABILITY_TIMEOUT


# ── 上傳與損壞的照片 ──

def test_upload_rejects_files_that_are_not_photos(client, broadcasts):
    response = _upload(client, b"this is not a photo")
    assert response.status_code == 400
    assert list(config.INCOMING_DIR.iterdir()) == []
    assert broadcasts == [] and pickup_codes.code_by_file == {}
    ok = _upload(client, _jpeg())
    assert ok.status_code == 200 and len(broadcasts) == 1


def test_damaged_photo_is_not_a_server_error(client):
    (config.INCOMING_DIR / "bad.jpg").write_bytes(b"broken")
    pickup_codes.code_to_file["ABCDEF"] = "bad.jpg"
    response = client.get("/api/photo/ABCDEF")
    assert response.status_code == 422
    assert "現場人員" in response.json()["detail"]


# ── 日誌 ──

def test_pickup_codes_stay_out_of_the_log(client, broadcasts, caplog):
    with caplog.at_level("INFO"):
        code = _upload(client, _jpeg()).json()["code"]
    assert "管理員上傳照片" in caplog.text
    assert code not in caplog.text


@pytest.mark.parametrize("line", [
    "🎫 取件碼已指派: a b.jpg → AB12CD", "✓ 管理員上傳照片: a.jpg → AB12CD", "✓ 客戶自拍合成: a.jpg → AB12CD",
])
def test_codes_in_old_logs_are_masked(line):
    assert Redactor().redact(line) == line.replace("AB12CD", "***")


# ── 操作紀錄不能被匿名請求灌滿 ──

def test_blocked_anonymous_logins_are_recorded_once_per_source():
    with patch.object(middleware, "_audit_blocked_logins", {}):
        assert not middleware._audit_login_repeat("192.0.2.1", 429)
        assert middleware._audit_login_repeat("192.0.2.1", 429)
        assert not middleware._audit_login_repeat("192.0.2.2", 429)
        assert not middleware._audit_login_repeat("192.0.2.1", 401)
        assert not middleware._audit_login_repeat("192.0.2.1", 401)


# ── 登入檢查不延長閒置期限 ──

def test_checking_login_does_not_extend_the_session(client, monkeypatch):
    calls = []
    monkeypatch.setattr(auth, "validate_session", lambda token, touch=True: calls.append(touch) or "admin")
    assert client.get("/api/auth/me").status_code == 200
    assert calls[-1] is False


# ── 系統重置 ──

@pytest.fixture
def reset_env(client, tmp_path, monkeypatch):
    for name in dir(config):
        value = getattr(config, name)
        if isinstance(value, Path) and STORAGE_DIR in value.parents:
            monkeypatch.setattr(config, name, tmp_path / value.relative_to(STORAGE_DIR))
    monkeypatch.setattr(app_state.runtime_settings, "_path", tmp_path / "system_settings.json", raising=False)

    async def confirmed(verification, *args, **kwargs):
        return verification._passed()

    monkeypatch.setattr(step_up.Confirmation, "confirm", confirmed)
    monkeypatch.setattr(line_bot, "reset", lambda: None)
    return client


def test_reset_reports_what_failed(reset_env, monkeypatch):
    def broken():
        raise RuntimeError("disk error")

    monkeypatch.setattr(line_bot, "reset", broken)
    body = reset_env.post(f"{ADMIN}/reset", json={"password": "x"}).json()
    assert body["ok"] is False
    assert "line_config" in body["failed"]
    assert "未完成" in body["message"]


def test_reset_keeps_line_credentials_from_the_environment(reset_env, monkeypatch):
    env = {"channel_secret": "s", "channel_access_token": "t"}
    started = []
    monkeypatch.setattr(connection_settings, "load_line_config", lambda: env)
    monkeypatch.setattr(connection_settings, "init_line_bot", started.append)
    body = reset_env.post(f"{ADMIN}/reset", json={"password": "x"}).json()
    assert started == [env], body


# ── 備份與初次設定 ──

def test_camera_style_file_names_can_be_backed_up():
    import zipfile
    name = "storage/incoming/IMG 12:30.jpg"
    with patch.object(backup, "_RESERVED_NAME_CHARS", ""):
        backup._validate_member(zipfile.ZipInfo(name))
        with pytest.raises(ValueError):
            backup._validate_member(zipfile.ZipInfo("storage/../x"))
    with patch.object(backup, "_RESERVED_NAME_CHARS", "\\:"):
        with pytest.raises(ValueError):
            backup._validate_member(zipfile.ZipInfo(name))


def test_first_run_setup_clears_every_settings_file():
    """實際的刪除在 app/clear_data.py，由 test_clear_data.py 以真正的檔案檢查；這裡檢查批次檔只從那裡清除。"""
    from app import clear_data

    cleared = {path for _, files, folders in clear_data._GROUPS for path in (*files, *folders)} | {config.PHOTO_CODES_FILE}
    for name in dir(config):
        value = getattr(config, name)
        if name.endswith(("_FILE", "_DIR")) and isinstance(value, Path) and config.STORAGE_DIR in value.parents:
            assert value in cleared, f"{name} 沒有被清除"
    script = (REPO / "first_run_setup.bat").read_text(encoding="utf-8", errors="replace")
    commands = "\n".join(line for line in script.splitlines() if not re.match(r"(?i)\s*(rem|echo)\b", line))
    assert "python.exe -X utf8 -m app.clear_data" in commands
    assert "storage" not in commands and re.findall(r"(?i)\bdel .*", commands) == ["del get-pip.py"] * 2


# ── ngrok 程序意外結束 ──

def test_dead_ngrok_process_is_not_reported_as_running():
    from pyngrok import process
    tunnel = SimpleNamespace(public_url="https://x.ngrok.app", pyngrok_config=SimpleNamespace(ngrok_path="/x/ngrok"))
    with patch.object(ngrok_manager, "_tunnel", tunnel), patch.object(process, "is_process_running", lambda path: True):
        assert ngrok_manager.is_active()
    with patch.object(ngrok_manager, "_tunnel", tunnel), patch.object(process, "is_process_running", lambda path: False):
        assert not ngrok_manager.is_active()
        assert ngrok_manager.get_tunnel_url() is None


# ── 後台頁面 ──

def test_admin_page_has_no_duplicate_functions():
    page = web.get_html("admin.html")
    names = re.findall(r"^    (?:async )?function (\w+)\(", page, re.M)
    assert len(names) == len(set(names)), sorted({n for n in names if names.count(n) > 1})


# ── 照片的共用流程 ──

def test_publish_is_the_same_for_watcher_and_routes(client, broadcasts):
    async def exercise():
        first = await photo_library.publish("a.jpg")
        again = await photo_library.publish("a.jpg")
        return first, again

    (code, announced), (same_code, announced_again) = asyncio.run(exercise())
    assert (code, announced, announced_again) == (same_code, True, False)
    assert [message["code"] for message in broadcasts] == [code]


def test_deleting_a_photo_removes_every_trace(client):
    code = pickup_codes.assign_code("a.jpg")
    pickup_codes.assign_code("b.jpg")
    for name in ("a.jpg", "b.jpg"):
        (config.INCOMING_DIR / name).write_bytes(_jpeg())
    thumbs = [config.THUMB_DIR / "a.jpg.thumb.webp", config.THUMB_DIR / "a.jpg.thumb.jpg",
              thumbnails.pub_thumb_path("a.jpg", "WEBP"), thumbnails.pub_thumb_path("a.jpg", "JPEG")]
    for thumb in thumbs:
        thumb.write_bytes(b"x")
    deleted, errors = photo_library.delete_photos([config.INCOMING_DIR / "a.jpg", config.INCOMING_DIR / "missing.jpg"])
    assert deleted == ["a.jpg"] and len(errors) == 1
    assert not any(thumb.exists() for thumb in thumbs)
    assert code not in pickup_codes.code_to_file
    assert (config.INCOMING_DIR / "b.jpg").exists() and "b.jpg" in pickup_codes.code_by_file


def test_reset_covers_every_storage_file(reset_env):
    files = []
    for name in dir(config):
        value = getattr(config, name)
        if name.endswith("_FILE") and isinstance(value, Path) and value.is_relative_to(config.INCOMING_DIR.parent):
            if value.name not in ("accounts.json", "photo_codes.json", "codes.json"):
                value.write_text("{}", encoding="utf-8")
                files.append(value)
    assert len(files) > 5
    body = reset_env.post(f"{ADMIN}/reset", json={"password": "x"}).json()
    assert body["failed"] == [], body
    assert [path.name for path in files if path.exists()] == []
