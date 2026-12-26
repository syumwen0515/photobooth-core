"""後台操作防呆：帳號名稱、字數與格數上限、底圖方向、設定錯誤說明、照片刪除通知。"""

import io
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import auth, config, main, realtime, site_settings, template_store
from app.routes import site
from app.runtime_settings import RuntimeSettings, SettingsValidationError
from mfa_helpers import operator_session, send_codes

PASSWORD = "admin-password-123"
ADMIN = config.API_ADMIN_PREFIX


@pytest.fixture
def client(tmp_path):
    auth._sessions.clear()
    with patch.object(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json"):
        auth.add_account("admin", PASSWORD)
        admin = TestClient(main.app)
        admin.cookies.set(config.SESSION_COOKIE_NAME, operator_session())
        admin.headers["X-CSRF-Token"] = admin.get("/api/auth/csrf").json()["token"]
        yield send_codes(admin)
    auth._sessions.clear()


# ── C14 帳號名稱 ──
@pytest.mark.parametrize("name", ["a", "x" * 33, "ad/min", "two words", "é名字", "tab\t1", "名字!"])
def test_new_account_names_are_checked(client, name):
    response = client.post(f"{ADMIN}/accounts", json={"username": name, "password": PASSWORD})
    assert response.status_code == 400
    assert "2 到 32 個字" in response.json()["detail"]


@pytest.mark.parametrize("name", ["小明", "staff_1", "a.b-c", "x" * 32])
def test_usual_account_names_are_accepted(client, name):
    assert client.post(f"{ADMIN}/accounts", json={"username": name, "password": PASSWORD}).status_code == 200


@pytest.mark.parametrize("name", ["ad/min", "..", "x" * 300, "two words", "a?b#c%2F", ""])
def test_any_old_account_can_change_password_and_be_deleted(client, name):
    accounts = auth._load_accounts()
    auth._save_accounts([*accounts, {**accounts[0], "username": name}])
    body = {"username": name, "new_password": "another-password-1", "current_password": PASSWORD}
    assert client.put(f"{ADMIN}/accounts/password", json=body).status_code == 200
    assert client.delete(f"{ADMIN}/accounts", params={"username": name}).status_code == 200
    assert auth.get_accounts() == ["admin"]


# ── C13 上限 ──
def test_long_homepage_text_is_refused_with_a_reason(client, monkeypatch):
    saved = []
    monkeypatch.setattr(site_settings, "save_index_text", saved.append)
    body = {"main_title": "字" * 31, "subtitle": "", "middle_text": "", "font": "Noto Sans JP"}
    response = client.post(f"{ADMIN}/index-text", json=body)
    assert (response.status_code, response.json()["detail"]) == (400, "「主標題」最多 30 字，目前 31 字")
    assert not saved
    assert client.post(f"{ADMIN}/index-text", json={**body, "main_title": "字" * 30}).status_code == 200
    assert saved[0]["main_title"] == "字" * 30


def test_long_watermark_is_refused(client, monkeypatch):
    monkeypatch.setattr(site_settings, "save_gallery_config", lambda _data: pytest.fail("不應儲存"))
    response = client.post(f"{ADMIN}/gallery-settings", json={"enabled": False, "watermark_text": "x" * 41})
    assert response.json()["detail"] == "「浮水印文字」最多 40 字，目前 41 字"


def _png(holes: int) -> bytes:
    image = Image.new("RGBA", (400, 100 * holes), (10, 20, 30, 255))
    draw = ImageDraw.Draw(image)
    for index in range(holes):
        draw.rectangle([50, 100 * index + 20, 350, 100 * index + 80], fill=(0, 0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def test_template_with_too_many_frames_is_refused(client, monkeypatch):
    monkeypatch.setattr(template_store, "save_templates", lambda _data: pytest.fail("不應儲存"))
    response = client.post(f"{ADMIN}/templates", files={"file": ("many.png", _png(config.TEMPLATE_MAX_SLOTS + 1), "image/png")})
    assert response.status_code == 400
    assert f"有 {config.TEMPLATE_MAX_SLOTS + 1} 個透明區域" in response.json()["detail"]


# ── C3 底圖 ──
def _rotated_photo(size) -> bytes:
    """相機橫放儲存、以方向資訊標記要轉 90° 的照片；轉正後上半部是紅色。"""
    image = Image.new("RGB", size, "blue")
    image.paste("red", (0, 0, size[0] // 2, size[1]))
    exif = Image.Exif()
    exif[0x0112] = 6
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


@pytest.mark.parametrize("size, expected", [((800, 600), (600, 800)), ((6000, 4000), (1920, 2880))])
def test_background_is_turned_upright(tmp_path, monkeypatch, size, expected):
    monkeypatch.setattr(config, "BG_DIR", tmp_path)
    assert site._process_bg_image(_rotated_photo(size)) == expected
    for name in ("bg.jpg", "bg.webp"):
        with Image.open(tmp_path / name) as image:
            assert image.size == expected
            red, _, blue = image.convert("RGB").getpixel((expected[0] // 2, expected[1] // 4))
            assert red > 200 > 60 > blue
            assert not image.getexif().get(0x0112)


def test_failed_background_keeps_the_old_one(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BG_DIR", tmp_path)
    (tmp_path / "bg.jpg").write_bytes(b"old")
    content = _rotated_photo((800, 600))
    with pytest.raises(Exception):
        site._process_bg_image(content[:len(content) // 2])
    assert [path.name for path in tmp_path.iterdir()] == ["bg.jpg"]
    assert (tmp_path / "bg.jpg").read_bytes() == b"old"


# ── H13 設定錯誤說明 ──
@pytest.mark.parametrize("key, value, message", [
    ("pickup_fail_window_seconds", 1, "「取件碼錯誤計算時間」必須介於 1 到 1440 分鐘 之間"),
    ("min_free_storage_bytes", -1, "「暫停自拍的剩餘空間」必須介於 0 到 1048576 MB 之間"),
    ("login_rate_limit", "5", "「登入速率限制」必須是整數"),
    ("admin_allowed_networks", ["abc"], "「管理員 IP 白名單」：「abc」不是有效的 IP 或 CIDR 網段"),
])
def test_setting_errors_use_the_names_and_units_on_screen(tmp_path, key, value, message):
    settings = RuntimeSettings(config.SYSTEM_SETTING_SPECS, tmp_path / "settings.json", {})
    with pytest.raises(SettingsValidationError, match=re.escape(message)):
        settings.update({key: value})


def test_setting_names_match_the_admin_page():
    script = (config.TEMPLATE_DIR / "admin/js/i18n.js").read_text(encoding="utf-8")
    shown = {}
    for key, text in re.findall(r"^\s*'((?:sys|access)\.\w+)':\s*'([^']*)',", script, re.MULTILINE):
        shown.setdefault(key.split(".")[1], text)  # 先出現的是中文
    for spec in config.SYSTEM_SETTING_SPECS:
        assert spec["label"] == shown[spec["key"]]


# ── D12 刪除通知 ──
def test_other_admin_pages_hear_about_deleted_photos(client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "INCOMING_DIR", tmp_path)
    monkeypatch.setattr("app.photo_library._forget", lambda _names: None)
    sent = []

    async def record(message):
        sent.append(message)

    monkeypatch.setattr(realtime.manager, "broadcast", record)
    for name in ("1.jpg", "2.jpg", "3.jpg"):
        (tmp_path / name).write_bytes(b"x")
    assert client.delete(f"{ADMIN}/incoming/1.jpg").status_code == 200
    assert client.request("DELETE", f"{ADMIN}/incoming", json={"password": PASSWORD}).json()["count"] == 2
    assert client.request("DELETE", f"{ADMIN}/incoming", json={"password": PASSWORD}).json()["count"] == 0
    assert sent == [{"type": "photos_deleted", "count": 1}, {"type": "photos_deleted", "count": 2}]
