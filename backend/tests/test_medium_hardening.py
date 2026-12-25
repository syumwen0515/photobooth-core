"""中風險修補：登入鎖定範圍、X-Forwarded-For 取值、IPv6 速率計數、LINE 查詢限制。"""
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import app_state, auth, config, line_bot, main, rate_limits, request_security


@pytest.fixture
def accounts(tmp_path):
    auth._sessions.clear()
    auth._failed_logins.clear()
    rate_limits.login_request_log.clear()
    with patch.object(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json"):
        auth.add_account("admin", "admin-password-123")
        yield
    auth._sessions.clear()
    auth._failed_logins.clear()
    rate_limits.login_request_log.clear()


def _login(ip: str, password: str) -> int:
    client = TestClient(main.app, client=(ip, 1234))
    csrf = client.get("/api/auth/csrf").json()["token"]
    return client.post(
        "/api/auth/login", json={"username": "admin", "password": password},
        headers={"X-CSRF-Token": csrf},
    ).status_code


def test_failed_logins_from_one_ip_do_not_lock_admin_out_elsewhere(accounts):
    for _ in range(5):
        assert _login("203.0.113.66", "wrong") == 401
    assert _login("203.0.113.66", "admin-password-123") == 429
    assert _login("198.51.100.10", "admin-password-123") == 200


def test_password_confirmation_failures_do_not_lock_login(accounts):
    for _ in range(5):
        assert not auth.verify_credentials("admin", "wrong", auth.CONFIRM_SCOPE)
    assert auth.is_account_locked("admin", auth.CONFIRM_SCOPE)
    assert not auth.is_account_locked("admin", "ip:198.51.100.10")
    assert _login("198.51.100.10", "admin-password-123") == 200


def test_stale_failed_logins_are_cleaned_up(accounts):
    auth.verify_credentials("nobody", "x", "ip:192.0.2.1")
    assert auth.cleanup_failed_logins() == 0
    record = auth._failed_logins[("nobody", "ip:192.0.2.1")]
    record["first_at"] = record["first_at"].replace(year=2000)
    assert auth.cleanup_failed_logins() == 1
    assert not auth._failed_logins


def _request(client_host: str, *forwarded: str):
    headers = SimpleNamespace(getlist=lambda name: list(forwarded))
    return SimpleNamespace(client=SimpleNamespace(host=client_host), headers=headers)


def test_forwarded_for_uses_rightmost_untrusted_hop():
    with patch.object(config, "TRUSTED_PROXY_IPS", {"127.0.0.1"}):
        # 代理附加模式：客人自己填的 1.2.3.4 在最左邊，不能被採用
        assert request_security.get_client_ip(_request("127.0.0.1", "1.2.3.4, 198.51.100.9")) == "198.51.100.9"
        # 代理覆寫模式
        assert request_security.get_client_ip(_request("127.0.0.1", "198.51.100.9")) == "198.51.100.9"
        # 多個 X-Forwarded-For 標頭行視為同一串
        assert request_security.get_client_ip(_request("127.0.0.1", "1.2.3.4", "198.51.100.9")) == "198.51.100.9"
        # 不是從可信代理來的連線，一律忽略標頭
        assert request_security.get_client_ip(_request("203.0.113.5", "198.51.100.9")) == "203.0.113.5"


def test_trusted_proxies_accept_cidr_and_skip_inner_proxies():
    with patch.object(config, "TRUSTED_PROXY_IPS", {"10.0.0.0/8"}):
        assert request_security.get_client_ip(_request("10.0.0.1", "1.2.3.4, 198.51.100.9, 10.0.0.2")) == "198.51.100.9"


def test_ipv6_rate_limits_count_the_whole_64():
    assert rate_limits.rate_limit_key("2001:db8:1:2:aaaa::1") == rate_limits.rate_limit_key("2001:db8:1:2:bbbb::2")
    assert rate_limits.rate_limit_key("2001:db8:1:2::1") != rate_limits.rate_limit_key("2001:db8:1:3::1")
    assert rate_limits.rate_limit_key("::ffff:192.0.2.1") == "192.0.2.1"
    assert rate_limits.rate_limit_key("192.0.2.1") == "192.0.2.1"
    rate_limits.code_request_log.clear()
    with patch.dict(app_state.runtime_settings._values, {"public_rate_limit": 2}):
        assert rate_limits.check_code_rate_limit("2001:db8:1:2::1")
        assert rate_limits.check_code_rate_limit("2001:db8:1:2::2")
        assert not rate_limits.check_code_rate_limit("2001:db8:1:2::3")
        assert rate_limits.check_code_rate_limit("2001:db8:9:9::1")
    rate_limits.code_request_log.clear()


def test_line_lookups_are_rate_limited_per_user():
    line_bot._user_attempts.clear()
    with patch.object(line_bot, "LINE_CODE_RATE_LIMIT", 3):
        assert all(line_bot._allow_lookup("U1") for _ in range(3))
        assert not line_bot._allow_lookup("U1")
        assert line_bot._allow_lookup("U2")
        line_bot._user_attempts["U1"] = [time.monotonic() - line_bot.LINE_CODE_RATE_WINDOW - 1] * 3
        assert line_bot._allow_lookup("U1")
    line_bot._user_attempts.clear()


def test_rate_limited_line_user_gets_no_lookup():
    line_bot._user_attempts.clear()
    lookups = []
    replies = []
    event = SimpleNamespace(
        source=SimpleNamespace(user_id="U9"), reply_token="r",
        message=SimpleNamespace(text="ABC234"),
    )

    class FakeApi:
        def __init__(self, _client):
            pass

        def reply_message(self, request, **_kwargs):
            replies.append(request.messages[0].text)

    with patch.object(line_bot, "LINE_CODE_RATE_LIMIT", 1), \
         patch.object(line_bot, "_code_lookup", lambda code: lookups.append(code)), \
         patch.object(line_bot, "MessagingApi", FakeApi), \
         patch.object(line_bot, "ApiClient", lambda _cfg: __import__("contextlib").nullcontext()):
        line_bot._on_message(event)
        line_bot._on_message(event)
    assert lookups == ["ABC234"]
    assert "頻繁" in replies[-1]
    line_bot._user_attempts.clear()


def test_legacy_sha256_account_costs_a_pbkdf2_round(accounts):
    """L7：舊 SHA-256 帳號也要花一次 PBKDF2 的時間，回應時間無法分辨帳號種類或是否存在。"""
    legacy = {"username": "old", "salt": "s", "algo": "sha256",
              "password_hash": auth._hash_password_sha256("pw", "s")}
    with patch.object(auth, "_hash_password_pbkdf2", wraps=auth._hash_password_pbkdf2) as pbkdf2:
        assert not auth._verify_password("wrong", legacy)
        assert pbkdf2.call_count == 1
        assert auth._verify_password("pw", legacy)
        assert pbkdf2.call_count == 2
    with patch.object(auth, "_hash_password_pbkdf2", wraps=auth._hash_password_pbkdf2) as pbkdf2:
        assert not auth.verify_credentials("ghost", "pw", "ip:192.0.2.9")
        assert pbkdf2.call_count == 1


def test_failed_login_table_is_capped_and_keeps_lockouts(accounts):
    """L7：隨機帳號名稱不會讓失敗紀錄無限成長；已鎖定的紀錄不會被擠掉。"""
    with patch.object(auth, "_FAILED_LOGINS_MAX_ENTRIES", 5), \
         patch.object(auth, "_hash_password_pbkdf2", return_value="x"):
        for _ in range(auth._LOGIN_MAX_ATTEMPTS):
            auth.verify_credentials("admin", "wrong", "ip:203.0.113.1")
        assert auth.is_account_locked("admin", "ip:203.0.113.1")
        for i in range(50):
            auth.verify_credentials(f"random{i}", "x", "ip:203.0.113.2")
        assert len(auth._failed_logins) <= 5
        assert auth.is_account_locked("admin", "ip:203.0.113.1")
        assert ("random49", "ip:203.0.113.2") in auth._failed_logins
