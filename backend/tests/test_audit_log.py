"""後台操作紀錄：誰、何時、從哪個 IP 做了哪個後台操作。"""
import csv
import io
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from mfa_helpers import finish_admin_setup, next_code, operator_session

from app import app_state, auth, config, main, rate_limits, site_settings
from app.runtime_settings import RuntimeSettings
from app.audit_log import AuditLog, clean_text
from app.config import (
    API_ADMIN_AUDIT_DOWNLOAD_ROUTE, API_ADMIN_AUDIT_ROUTE, API_ADMIN_LOGS_DOWNLOAD_ROUTE,
    API_ADMIN_PREFIX, API_AUTH_PREFIX, AUDIT_ACTION_LABELS, AUDIT_GET_ROUTES, AUDIT_SKIP_ROUTES,
)

PASSWORD = "admin-password-123"


# ── AuditLog 單元測試 ──

def _record(store, actor="admin", status=200, **extra):
    return store.record(actor=actor, ip="203.0.113.5", method="POST", path="/api/admin/x",
                        route="/api/admin/x", action="測試", status=status, **extra)


def test_ids_increase_and_continue_after_restart(tmp_path):
    store = AuditLog(tmp_path, "audit.log", 64 * 1024, 2)
    assert [_record(store)["id"] for _ in range(3)] == [1, 2, 3]
    reopened = AuditLog(tmp_path, "audit.log", 64 * 1024, 2)
    assert _record(reopened)["id"] == 4


def test_results_by_status(tmp_path):
    store = AuditLog(tmp_path, "audit.log", 64 * 1024, 2)
    assert _record(store, status=200)["result"] == "ok"
    assert _record(store, status=403)["result"] == "denied"
    assert _record(store, status=401)["result"] == "denied"
    assert _record(store, status=500)["result"] == "failed"


def test_newest_first_paging_does_not_repeat_or_skip(tmp_path):
    store = AuditLog(tmp_path, "audit.log", 64 * 1024, 2)
    for i in range(25):
        _record(store, detail={"n": i})
    seen = []
    page = store.read(limit=7)
    seen += [e["detail"]["n"] for e in page["entries"]]
    while page["has_more"]:
        _record(store, detail={"n": "new"})  # 翻頁期間持續寫入
        page = store.read(limit=7, before_id=page["next_before_id"])
        seen += [e["detail"]["n"] for e in page["entries"]]
    assert seen == list(range(24, -1, -1))


def test_rotation_keeps_order_and_ids(tmp_path):
    store = AuditLog(tmp_path, "audit.log", 64 * 1024, 3)
    for i in range(1200):
        _record(store, detail={"pad": "x" * 60})
    assert len(store.files()) > 1
    ids = [e["id"] for e in store.filtered()]
    assert ids == sorted(ids)
    assert ids[-1] == 1200
    assert store.total_bytes() <= 64 * 1024 * 4


def test_filters(tmp_path):
    store = AuditLog(tmp_path, "audit.log", 64 * 1024, 2)
    _record(store, actor="admin")
    _record(store, actor="staff", status=403)
    _record(store, actor="staff", detail={"filename": "photo_123.jpg"})
    assert len(store.read(actor="staff")["entries"]) == 2
    assert len(store.read(result="denied")["entries"]) == 1
    assert len(store.read(query="PHOTO_123")["entries"]) == 1
    assert store.read()["actors"] == ["admin", "staff"]


def test_text_from_requests_is_cleaned():
    assert clean_text("evil\nname\x1b[31m") == "evil?name?[31m"
    assert len(clean_text("a" * 500)) == 200


def test_unwritable_directory_reports_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    store = AuditLog(blocker / "logs", "audit.log", 64 * 1024, 2)
    assert _record(store) is None
    assert "無法寫入操作紀錄" in store.error


# ── 每條後台路由都有名稱 ──

def test_every_admin_action_route_has_a_label():
    missing = []
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith((API_ADMIN_PREFIX + "/", API_AUTH_PREFIX + "/")):
            continue
        for method in getattr(route, "methods", set()) or set():
            if method in ("GET", "HEAD") and path not in AUDIT_GET_ROUTES:
                continue
            if (method, path) in AUDIT_SKIP_ROUTES:
                continue
            if (method, path) not in AUDIT_ACTION_LABELS:
                missing.append(f"{method} {path}")
    assert missing == []


# ── 透過 API 的整合測試 ──

@pytest.fixture
def audit(tmp_path):
    store = AuditLog(tmp_path / "logs", "audit.log", 256 * 1024, 2)
    auth._sessions.clear()
    auth._failed_logins.clear()
    rate_limits.login_request_log.clear()
    with patch.object(app_state, "audit_log", store), \
            patch.object(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json"), \
            patch.object(config, "GALLERY_CONFIG_FILE", tmp_path / "gallery_config.json"), \
            patch.object(site_settings, "gallery_config_cache", None):
        auth.add_account("admin", PASSWORD)
        auth.add_account("staff", PASSWORD)
        yield store
    auth._sessions.clear()
    auth._failed_logins.clear()
    rate_limits.login_request_log.clear()


def _client(ip="198.51.100.7", user=None):
    client = TestClient(main.app, client=(ip, 1234))
    if user:
        client.cookies.set(config.SESSION_COOKIE_NAME, operator_session(user))
    csrf = client.get("/api/auth/csrf").json()["token"]
    return client, {"X-CSRF-Token": csrf}


def _entries(store):
    return store.filtered()


def test_admin_change_is_recorded_with_actor_ip_and_label(audit):
    client, headers = _client(user="admin")
    response = client.post(f"{API_ADMIN_PREFIX}/gallery-settings",
                           json={"enabled": False, "watermark_text": "wm"}, headers=headers)
    assert response.status_code == 200, response.text
    [entry] = _entries(audit)
    assert entry["actor"] == "admin"
    assert entry["ip"] == "198.51.100.7"
    assert entry["action"] == "修改公開相簿設定"
    assert entry["result"] == "ok"
    assert entry["time"]


def test_account_name_is_kept_and_passwords_are_not(audit):
    client, headers = _client(user="admin")
    code = next_code()
    response = client.put(f"{API_ADMIN_PREFIX}/accounts/password",
                          json={"username": "staff", "current_password": PASSWORD, "new_password": "brand-new-secret-9", "code": code},
                          headers=headers)
    assert response.status_code == 200, response.text
    [entry] = _entries(audit)
    assert entry["action"] == "修改密碼"
    assert entry["detail"] == {"username": "staff", "method": "驗證碼"}
    raw = audit.path.read_text(encoding="utf-8")
    assert PASSWORD not in raw and "brand-new-secret-9" not in raw and code not in raw


def test_logged_in_user_blocked_by_csrf_is_recorded_as_denied(audit):
    client, _ = _client(user="staff")
    assert client.delete(f"{API_ADMIN_PREFIX}/accounts?username=admin").status_code == 403
    [entry] = _entries(audit)
    assert entry["actor"] == "staff"
    assert entry["action"] == "刪除帳號"  # 被 middleware 擋下仍能對應到路由名稱
    assert entry["result"] == "denied"


def test_permission_denied_is_recorded(audit):
    client, headers = _client(user="staff")
    assert client.post(f"{API_ADMIN_PREFIX}/accounts", json={"username": "x1", "password": "p" * 12},
                       headers=headers).status_code == 403
    [entry] = _entries(audit)
    assert (entry["actor"], entry["action"], entry["result"]) == ("staff", "新增帳號", "denied")


def test_anonymous_requests_and_plain_views_are_not_recorded(audit):
    client, headers = _client()
    assert client.post(f"{API_ADMIN_PREFIX}/gallery-settings", json={"enabled": True, "watermark_text": ""},
                       headers=headers).status_code == 401
    admin, _ = _client(user="admin")
    assert admin.get(f"{API_ADMIN_PREFIX}/accounts").status_code == 200
    assert admin.get(API_ADMIN_AUDIT_ROUTE).status_code == 200
    assert _entries(audit) == []


def test_login_success_failure_and_logout(audit):
    client, headers = _client(ip="192.0.2.44")
    assert client.post("/api/auth/login", json={"username": "admin", "password": "wrong"},
                       headers=headers).status_code == 401
    assert client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD},
                       headers=headers).status_code == 200
    secret, codes = finish_admin_setup(client)
    headers = {"X-CSRF-Token": client.get("/api/auth/csrf").json()["token"]}  # 登入後換新 token
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    entries = _entries(audit)
    assert [(e["action"], e["actor"], e["result"]) for e in entries] == [
        ("登入", "admin", "denied"), ("登入", "admin", "ok"), ("輸入設定授權碼", "admin", "ok"),
        ("取得兩步驟驗證設定", "admin", "ok"), ("首次設定兩步驟驗證", "admin", "ok"), ("登出", "admin", "ok"),
    ]
    assert entries[1]["detail"] == {"result": "密碼正確，等待第二步"}
    written = audit.path.read_text(encoding="utf-8")
    assert not any(value in written for value in (secret, *codes))
    assert all(e["ip"] == "192.0.2.44" for e in entries)
    assert PASSWORD not in audit.path.read_text(encoding="utf-8")


def test_downloads_are_recorded(audit):
    client, _ = _client(user="admin")
    assert client.get(API_ADMIN_LOGS_DOWNLOAD_ROUTE).status_code == 200
    assert client.get(API_ADMIN_AUDIT_DOWNLOAD_ROUTE).status_code == 200
    assert [e["action"] for e in _entries(audit)] == ["下載系統日誌", "下載操作紀錄"]


def test_system_settings_change_lists_changed_keys(audit):
    client, headers = _client(user="admin")
    with patch.object(app_state, "runtime_settings",
                      RuntimeSettings(config.SYSTEM_SETTING_SPECS, audit.directory / "settings.json",
                                           environ={})):
        response = client.put(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE,
                              json={"values": {"login_rate_limit": 20}}, headers=headers)
        assert response.status_code == 200, response.text
    [entry] = _entries(audit)
    assert entry["detail"]["changed"] == ["login_rate_limit"]


def test_viewer_is_super_admin_only(audit):
    staff, _ = _client(user="staff")
    assert staff.get(API_ADMIN_AUDIT_ROUTE).status_code == 403
    assert staff.get(API_ADMIN_AUDIT_DOWNLOAD_ROUTE).status_code == 403
    anon, _ = _client()
    assert anon.get(API_ADMIN_AUDIT_ROUTE).status_code == 401


def test_view_filters_and_paging(audit):
    for i in range(5):
        app_state.audit_log.record(actor="staff", ip="10.0.0.1", method="POST", path=f"/p/{i}", route="/p",
                               action="測試", status=200)
    app_state.audit_log.record(actor="admin", ip="10.0.0.2", method="POST", path="/q", route="/q",
                           action="其他", status=403)
    client, _ = _client(user="admin")
    data = client.get(API_ADMIN_AUDIT_ROUTE, params={"limit": 2}).json()
    assert [e["id"] for e in data["entries"]] == [6, 5]
    assert data["has_more"] and data["next_before_id"] == 5
    data = client.get(API_ADMIN_AUDIT_ROUTE, params={"limit": 2, "before_id": 5}).json()
    assert [e["id"] for e in data["entries"]] == [4, 3]
    assert len(client.get(API_ADMIN_AUDIT_ROUTE, params={"actor": "staff"}).json()["entries"]) == 5
    assert len(client.get(API_ADMIN_AUDIT_ROUTE, params={"result": "denied"}).json()["entries"]) == 1
    assert client.get(API_ADMIN_AUDIT_ROUTE, params={"result": "bogus"}).status_code == 400


def test_csv_download_escapes_formulas(audit):
    app_state.audit_log.record(actor="=cmd|' /C calc'!A0", ip="10.0.0.1", method="POST", path="/x", route="/x",
                           action="登入", status=401)
    client, _ = _client(user="admin")
    response = client.get(API_ADMIN_AUDIT_DOWNLOAD_ROUTE)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert rows[0][0] == "id"
    assert rows[1][2].startswith("'=")
