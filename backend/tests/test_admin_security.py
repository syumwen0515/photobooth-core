from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import app_state, auth, config, main, rate_limits
from mfa_helpers import operator_session, send_codes


def test_csrf_requires_token_and_rejects_untrusted_origin():
    auth._sessions.clear()
    rate_limits.login_request_log.clear()
    client = TestClient(main.app)
    auth.create_session("staff")
    staff = auth.identity_of(auth.find_account("staff"))
    with patch.object(auth, "authenticate", return_value=staff):
        assert client.post("/api/auth/login", json={"username": "staff", "password": "x"}).status_code == 403
        csrf = client.get("/api/auth/csrf").json()["token"]
        headers = {"X-CSRF-Token": csrf}
        assert client.post(
            "/api/auth/login", json={"username": "staff", "password": "x"},
            headers={**headers, "Origin": "https://attacker.example"},
        ).status_code == 403
        response = client.post(
            "/api/auth/login", json={"username": "staff", "password": "x"},
            headers={**headers, "Origin": "http://testserver"},
        )
        assert response.status_code == 200
        assert client.post("/api/auth/logout", headers=headers).status_code == 403
        csrf = client.get("/api/auth/csrf").json()["token"]
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    auth._sessions.clear()


def test_admin_allowlist_uses_only_trusted_proxy():
    client = TestClient(main.app, client=("192.0.2.1", 1234))
    with patch.dict(app_state.runtime_settings._values, {"admin_allowed_networks": ["198.51.100.0/24"]}):
        headers = {"X-Forwarded-For": "198.51.100.9"}
        assert client.get("/login", headers=headers).status_code == 403
        assert client.get("/api/gallery", headers=headers).status_code == 200
        with patch.object(config, "TRUSTED_PROXY_IPS", {"192.0.2.1"}):
            assert client.get("/login", headers=headers).status_code == 200
            assert client.get("/login", headers={"X-Forwarded-For": "not-an-ip"}).status_code == 403


def test_admin_allowlist_applies_to_websocket_and_ipv6():
    auth._sessions.clear()
    token = auth.create_session("staff")
    client = TestClient(main.app, client=("2001:db8::1", 1234))
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    with patch.dict(app_state.runtime_settings._values, {"admin_allowed_networks": ["2001:db8::/32"]}):
        with client.websocket_connect("/ws/photos"):
            pass
    with patch.dict(app_state.runtime_settings._values, {"admin_allowed_networks": ["2001:db9::/32"]}):
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/ws/photos"):
                pass
        assert exc.value.code == 1008
    auth._sessions.clear()


def test_websocket_rejects_cross_origin():
    auth._sessions.clear()
    token = auth.create_session("staff")
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/photos", headers={"Origin": "https://attacker.example"}):
            pass
    assert exc.value.code == 1008
    auth._sessions.clear()


def test_production_origin_does_not_trust_host_header():
    client = TestClient(main.app)
    with patch.object(config, "PRODUCTION_MODE", True), patch.object(
        config, "PUBLIC_BASE_URL", "https://photo.example"
    ):
        response = client.get(
            "/api/auth/csrf",
            headers={"Host": "attacker.example", "Origin": "http://attacker.example"},
        )
        assert response.status_code == 403
        assert client.get(
            "/api/auth/csrf", headers={"Origin": "https://photo.example"}
        ).status_code == 200


def test_session_non_http_checks_do_not_refresh_idle_time():
    token = auth.create_session("staff")
    old = datetime.now() - timedelta(hours=1)
    auth._sessions[token]["last_seen_at"] = old
    assert auth.validate_session(token, touch=False) == "staff"
    assert auth.session_remaining_seconds(token) > 0
    assert auth._sessions[token]["last_seen_at"] == old
    assert auth.validate_session(token) == "staff"
    assert auth._sessions[token]["last_seen_at"] > old
    auth.destroy_session(token)


def test_absolute_session_expiry_overrides_recent_activity():
    token = auth.create_session("staff")
    auth._sessions[token]["created_at"] = datetime.now() - timedelta(hours=auth.SESSION_MAX_TTL_HOURS)
    assert auth.validate_session(token, touch=False) is None


def test_websocket_closes_after_idle_expiry_without_refresh():
    auth._sessions.clear()
    token = auth.create_session("staff")
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    with patch.object(auth, "SESSION_IDLE_TTL_HOURS", 0.00005):
        with client.websocket_connect("/ws/photos") as ws:
            message = ws.receive()
            assert message["type"] == "websocket.close"
            assert message["code"] == 1008
    assert token not in auth._sessions


def test_websocket_closes_on_logout():
    auth._sessions.clear()
    token = auth.create_session("staff")
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    csrf = client.get("/api/auth/csrf").json()["token"]
    with client.websocket_connect("/ws/photos") as ws:
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
        message = ws.receive()
        assert message["type"] == "websocket.close"
        assert message["code"] == 1008
    assert token not in auth._sessions


@pytest.mark.parametrize("operation", ["password", "delete"])
def test_websocket_closes_when_admin_revokes_user(tmp_path, operation):
    auth._sessions.clear()
    with patch.object(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json"):
        auth.add_account("admin", "admin-password-123")
        auth.add_account("staff", "staff-password-123")
        admin_token = operator_session()
        staff_token = auth.create_session("staff")
        admin = send_codes(TestClient(main.app))
        staff = TestClient(main.app)
        admin.cookies.set(config.SESSION_COOKIE_NAME, admin_token)
        staff.cookies.set(config.SESSION_COOKIE_NAME, staff_token)
        csrf = admin.get("/api/auth/csrf").json()["token"]
        headers = {"X-CSRF-Token": csrf}
        with staff.websocket_connect("/ws/photos") as ws:
            if operation == "password":
                response = admin.put(
                    "/api/admin/accounts/password",
                    json={"username": "staff", "new_password": "updated-password-123", "current_password": "admin-password-123"}, headers=headers,
                )
            else:
                response = admin.delete("/api/admin/accounts?username=staff", headers=headers)
            assert response.status_code == 200
            assert ws.receive()["code"] == 1008
    auth._sessions.clear()
