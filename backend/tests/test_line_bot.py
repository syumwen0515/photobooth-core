"""LINE BOT：什麼訊息要回、回什麼、LINE 出錯時的處理，以及憑證驗證。"""

import base64
import hashlib
import hmac
import json
import logging

import pytest
from fastapi.testclient import TestClient
from linebot.v3.messaging import ApiException

from app import auth, config, connection_settings, line_bot, main, pickup_codes
from mfa_helpers import operator_session

SECRET = "channel-secret-value"
API = f"{config.API_ADMIN_PREFIX}/line"
USER = {"type": "user", "userId": "U" + "1" * 32}
GROUP = {"type": "group", "groupId": "C" + "2" * 32, "userId": "U" + "1" * 32}


class FakeLine:
    """代替 LINE 的 Messaging API。"""

    def __init__(self):
        self.replies, self.timeouts = [], []
        self.reply_error = self.info_error = None

    def __call__(self, _client):
        return self

    def reply_message(self, request, _request_timeout=None):
        self.timeouts.append(_request_timeout)
        if self.reply_error:
            raise self.reply_error
        self.replies.append(request.messages[0].text)

    def get_bot_info(self, _request_timeout=None):
        self.timeouts.append(_request_timeout)
        if self.info_error:
            raise self.info_error
        return type("Info", (), {"display_name": "風嶺拍貼機"})()


@pytest.fixture
def line(tmp_path, monkeypatch):
    monkeypatch.delenv("LINE_CHANNEL_SECRET", raising=False)
    monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(config, "LINE_CONFIG_FILE", tmp_path / "line_config.json")
    monkeypatch.setattr(config, "INCOMING_DIR", tmp_path)  # 照片不在時，LINE 和網頁一樣回覆找不到
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (tmp_path / name).write_bytes(b"x")
    monkeypatch.setattr(pickup_codes, "code_to_file", {"ABC234": "a.jpg", "ABCD2345": "b.jpg", "THANKS": "c.jpg"})
    monkeypatch.setattr(connection_settings, "get_public_base_url", lambda: "https://photo.example.com")
    fake = FakeLine()
    monkeypatch.setattr(line_bot, "MessagingApi", fake)
    line_bot._user_attempts.clear()
    connection_settings.init_line_bot({"channel_secret": SECRET, "channel_access_token": "token"})
    yield fake
    line_bot._user_attempts.clear()
    line_bot.reset()


def webhook(*messages, source=USER, secret=SECRET):
    events = [{
        "type": "message", "mode": "active", "timestamp": 1, "webhookEventId": f"e{i}", "replyToken": f"r{i}",
        "deliveryContext": {"isRedelivery": False}, "source": source,
        "message": message if isinstance(message, dict)
        else {"type": "text", "id": "1", "text": message, "quoteToken": "q"},
    } for i, message in enumerate(messages)]
    body = json.dumps({"destination": "U0", "events": events}).encode()
    signature = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return TestClient(main.app).post("/api/line/webhook", content=body, headers={"X-Line-Signature": signature})


# ── E1、E2 什麼訊息要回 ──────────────────────────────────────

@pytest.mark.parametrize("text", ["ABC234", " abc-234 ", "abc 234", "ＡＢＣ２３４", "ABC－234"])
def test_codes_are_accepted_as_on_the_pickup_page(line, text):
    assert webhook(text).status_code == 200
    assert line.replies[0].endswith("https://photo.example.com/download/ABC234")


def test_eight_character_codes_work(line):
    webhook("abcd-2345")
    assert "/download/ABCD2345" in line.replies[0]


@pytest.mark.parametrize("message", [
    "你好", "ABC23", "ABC230", "https://example.com",
    {"type": "sticker", "id": "1", "packageId": "1", "stickerId": "1", "stickerResourceType": "STATIC", "quoteToken": "q"},
])
def test_other_messages_get_instructions_in_a_private_chat_only(line, message):
    webhook(message)
    assert line.replies == [line_bot.HELP_TEXT]
    webhook(message, source=GROUP)
    webhook(message, source={"type": "room", "roomId": "R1"})
    assert len(line.replies) == 1
    assert not line_bot._user_attempts  # 沒有查詢取件碼就不佔用次數


def test_unknown_codes(line):
    webhook("ZZZ999")
    webhook("ZZZ999", source=GROUP)
    assert line.replies == [line_bot.NOT_FOUND_TEXT] * 2
    webhook("please", source=GROUP)  # 像取件碼的英文單字：群組裡不打擾
    assert len(line.replies) == 2
    webhook("thanks", source=GROUP)  # 真的有這個取件碼就照樣回覆
    assert "/download/THANKS" in line.replies[2]


# ── E3、E4 沒有外網網址與出錯 ────────────────────────────────

def test_without_a_public_address_guests_are_sent_to_the_pickup_page(line, monkeypatch):
    monkeypatch.setattr(line_bot, "_get_base_url", lambda: "")
    webhook("abc234")
    assert "取件頁" in line.replies[0] and "ABC234" in line.replies[0] and "/download" not in line.replies[0]


@pytest.mark.parametrize("error", [ApiException(status=429, reason="Too Many"), OSError("timeout")])
def test_line_errors_are_logged_but_not_reported_as_ours(line, caplog, error):
    line.reply_error = error
    with caplog.at_level(logging.WARNING):
        assert webhook("abc234", "你好").status_code == 200
    assert len(line.timeouts) == 2  # 第一則失敗，第二則仍會處理
    assert line.timeouts[0] == config.LINE_API_TIMEOUT_SECONDS
    assert "LINE" in caplog.text and USER["userId"] not in caplog.text and "ABC234" not in caplog.text


def test_users_without_an_id_are_counted_per_chat(line, monkeypatch):
    monkeypatch.setattr(line_bot, "LINE_CODE_RATE_LIMIT", 1)
    one, two = {"type": "group", "groupId": "C1"}, {"type": "group", "groupId": "C2"}
    webhook("abc234", source=one)
    webhook("abc234", source=one)  # 群組超過次數時不洗版
    webhook("abc234", source=two)
    assert len(line.replies) == 2 and all("/download/" in text for text in line.replies)


# ── C4、C5、C6 憑證 ──────────────────────────────────────────

@pytest.fixture
def admin(line, monkeypatch):
    monkeypatch.setattr(auth, "_sessions", {})
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, operator_session("admin"))
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    return client


CREDENTIALS = {"channel_secret": " new-secret ", "channel_access_token": "new-token"}


def test_saving_shows_the_account_name(admin):
    body = admin.post(f"{API}/config", json=CREDENTIALS).json()
    assert body["verification"]["state"] == "verified" and body["verification"]["name"] == "風嶺拍貼機"
    assert connection_settings.load_line_config() == {"channel_secret": "new-secret", "channel_access_token": "new-token"}
    assert admin.get(f"{API}/config").json()["verification"]["name"] == "風嶺拍貼機"


def test_rejected_token_is_not_saved(admin, line):
    line.info_error = ApiException(status=401, reason="Unauthorized")
    response = admin.post(f"{API}/config", json=CREDENTIALS)
    assert response.status_code == 400 and "Access Token" in response.json()["detail"]
    assert not config.LINE_CONFIG_FILE.exists()


@pytest.mark.parametrize("error", [OSError("unreachable"), ApiException(status=500, reason="x")])
def test_unreachable_line_still_saves_as_unverified_and_can_be_retested(admin, line, error):
    line.info_error = error
    body = admin.post(f"{API}/config", json=CREDENTIALS).json()
    assert body["verification"]["state"] == "unverified" and config.LINE_CONFIG_FILE.exists()
    line.info_error = None
    assert admin.post(f"{API}/verify").json()["verification"]["state"] == "verified"


@pytest.mark.parametrize("bad", ["", "   ", "中文", "two words"])
def test_malformed_credentials_are_refused(admin, line, bad):
    assert admin.post(f"{API}/config", json={**CREDENTIALS, "channel_access_token": bad}).status_code == 400
    assert not line.timeouts  # 沒有送去 LINE


def test_wrong_channel_secret_is_reported_until_a_valid_webhook(admin):
    assert admin.get(f"{API}/config").json()["signature_rejected"] is False
    assert webhook("abc234", secret="wrong").status_code == 400
    assert admin.get(f"{API}/config").json()["signature_rejected"] is True
    webhook("abc234")
    webhook("abc234", secret="wrong")  # 已確認正確後，外人亂送的請求不會造成誤報
    assert admin.get(f"{API}/config").json()["signature_rejected"] is False


def test_clearing_credentials_stops_the_bot(admin):
    admin.post(f"{API}/config", json=CREDENTIALS)
    assert admin.delete(f"{API}/config").status_code == 200
    body = admin.get(f"{API}/config").json()
    assert (body["configured"], body["has_stored"]) == (False, False)
    assert webhook("abc234").status_code == 503


def test_environment_credentials_are_locked(admin, monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_SECRET", "env-secret")
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "env-token")
    assert admin.get(f"{API}/config").json()["from_env"] is True
    assert admin.post(f"{API}/config", json=CREDENTIALS).status_code == 409
    assert admin.delete(f"{API}/config").status_code == 200
    assert admin.get(f"{API}/config").json()["configured"] is True  # 繼續使用環境變數
