"""高風險操作的再次驗證：每次驗證不能共用、範圍與期限、撤銷、競爭條件，以及備份與金鑰的保護。

競爭條件以 Gate（Event）與 Barrier 指定誰先執行。
"""
import hashlib
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import (
    account_lock, app_state, auth, cloudflared_manager, config, line_bot, mfa_accounts, mfa_limits,
    mfa_tickets, pickup_access, pickup_codes, pickup_sessions, restore_flow, route_security, step_up, tunnels,
)
from app.routes import reset
from mfa_helpers import enable, finish_admin_setup, fresh_totp, grant, post
from race_helpers import WAIT, Gate, interrupt
from test_mfa_login import (  # noqa: F401 — fixture 由 pytest 依名稱取用
    ADMIN, MFA, STAFF, _client, _password, _sign_in, _signed_in, accounts, admin, staff,
)
from test_mfa_races import _log_out, _same_browser, _send, writes  # noqa: F401

STEP_UP = "/api/admin/step-up"
ACCOUNTS, CONNECTIONS = step_up.ACCOUNTS, step_up.CONNECTIONS
ACCESS_CHANGE = {"values": {"csrf_trusted_origins": []}}
LIMIT_CHANGE = {"values": {"login_rate_limit": 20}}
SETTINGS = "/api/admin/system-settings"

LEFTOVER_STATE = "0" * 64
PHOTO_REVISION = "7-1700000000000000000-1800000000000000000"  # 大小、修改時間、改變時間

# 每次驗證的操作：路由 → (方法, 網址, 除了密碼與驗證碼以外的內容)
EVERY_TIME = {
    ("POST", "/api/admin/backup"): ("/api/admin/backup", {"include_sensitive": True}),
    ("POST", "/api/admin/backup/{job_id}/download"): ("/api/admin/backup/job/download", {}),
    ("POST", "/api/admin/backup/{job_id}/key"): ("/api/admin/backup/job/key", {}),
    ("POST", "/api/admin/restore/{pending_id}/confirm"): ("/api/admin/restore/one/confirm", {}),
    ("POST", "/api/admin/restore/previous/{name}/delete"): ("/api/admin/restore/previous/old/delete", {}),
    ("POST", "/api/admin/reset"): ("/api/admin/reset", {}),
    ("DELETE", "/api/admin/backup/{job_id}"): ("/api/admin/backup/job", {}),
    ("DELETE", "/api/admin/incoming"): ("/api/admin/incoming", {}),
    ("POST", "/api/admin/incoming/delete"): ("/api/admin/incoming/delete", {"filenames": ["a.jpg"]}),
    ("POST", "/api/admin/pickup/upgrade"): ("/api/admin/pickup/upgrade", {"token": "x", "terms": {"unlimited": True}}),
    ("POST", "/api/admin/pickup/open"): ("/api/admin/pickup/open", {"filenames": ["a.jpg"], "token": "x", "terms": {"unlimited": True}}),
    # 場次與期限在這裡測的是需要每次驗證的那一種情況；其他情況在 test_pickup_sessions_api.py
    ("POST", "/api/admin/pickup/sessions"): ("/api/admin/pickup/sessions", {
        "name": "活動", "ends_at": 4_000_000_000, "grace_hours": 24, "request_id": "0" * 32, "intake": "x"}),
    ("POST", "/api/admin/pickup/sessions/change"): (
        "/api/admin/pickup/sessions/change", {"session_id": "0" * 16, "version": 1, "ends_at": 4_000_000_000, "grace_hours": 0}),
    ("POST", "/api/admin/pickup/sessions/revoke"): ("/api/admin/pickup/sessions/revoke", {"session_id": "0" * 16, "version": 1}),
    ("POST", "/api/admin/pickup/move"): (
        "/api/admin/pickup/move", {"photos": [{"filename": "a.jpg", "version": "x"}], "session_id": "unlimited"}),
    ("POST", "/api/admin/pickup/limit"): ("/api/admin/pickup/limit", {"filename": "a.jpg", "version": "x", "until": 4_000_000_000}),
    ("POST", "/api/admin/pickup/clock"): ("/api/admin/pickup/clock", {"problem": "rebuilt", "expiring": 0, "offset": 0}),
    ("POST", "/api/admin/pickup/intake"): ("/api/admin/pickup/intake", {"policy": "unlimited", "version": "x"}),
    ("POST", "/api/admin/pickup/replacement"): (
        "/api/admin/pickup/replacement", {"filename": "a.jpg", "revision": PHOTO_REVISION, "same": True}),
    ("POST", "/api/admin/pickup/revoke-selected"): (
        "/api/admin/pickup/revoke-selected", {"photos": [{"filename": "a.jpg", "version": "x"}], "hide_gallery": False}),
    # 這裡測的是重新開放；目前可以取件的補發只需要 10 分鐘內驗證過，在 test_pickup_revocation.py
    ("POST", "/api/admin/pickup/reissue"): ("/api/admin/pickup/reissue", {"filename": "a.jpg", "version": "x"}),
    ("POST", "/api/admin/gallery-settings"): ("/api/admin/gallery-settings", {"enabled": True, "watermark_text": ""}),
    ("PUT", "/api/admin/accounts/password"): (
        "/api/admin/accounts/password", {"username": "other", "new_password": "changed-password-1"}),
    ("PUT", "/api/admin/ngrok/traffic-policy"): ("/api/admin/ngrok/traffic-policy", {"yaml": ""}),
    ("POST", "/api/admin/tunnel/event-mode"): ("/api/admin/tunnel/event-mode", {"minutes": 60}),
    ("POST", "/api/admin/tunnel/exception-start"): (
        "/api/admin/tunnel/exception-start", {"provider": "ngrok", "leftover_state": LEFTOVER_STATE}),
    ("POST", "/api/admin/tunnel/leftovers/dismiss"): ("/api/admin/tunnel/leftovers/dismiss", {"leftover_state": LEFTOVER_STATE}),
    ("POST", "/api/admin/step-up"): (STEP_UP, {"scope": ACCOUNTS}),
    ("PUT", SETTINGS): (SETTINGS, ACCESS_CHANGE),
    ("POST", "/api/admin/mfa/enroll"): (f"{MFA}/enroll", {}),
    ("POST", "/api/admin/mfa/recovery-codes"): (f"{MFA}/recovery-codes", {}),
    ("POST", "/api/admin/mfa/reset"): (f"{MFA}/reset", {"username": "other"}),
    ("POST", "/api/admin/mfa/disable"): (f"{MFA}/disable", {}),
}
MFA_CHANGES = [key for key in EVERY_TIME if "/mfa/" in key[1]]  # 可以改用復原碼
RUNNABLE = [key for key in EVERY_TIME if key[1] != "/api/admin/mfa/disable"]  # admin 不能關閉自己的
# 同一範圍 10 分鐘內免重複的操作
SCOPED = {
    ACCOUNTS: {
        ("POST", "/api/admin/accounts"): ("/api/admin/accounts", {"username": "new", "password": "new-password-1"}),
        ("DELETE", "/api/admin/accounts"): ("/api/admin/accounts?username=other", None),
    },
    CONNECTIONS: {
        ("POST", "/api/admin/ngrok/domain"): ("/api/admin/ngrok/domain", {"domain": "photo.example.com"}),
        ("POST", "/api/admin/ngrok/token"): ("/api/admin/ngrok/token", {"auth_token": "t"}),
        ("DELETE", "/api/admin/ngrok/config"): ("/api/admin/ngrok/config", None),
        ("POST", "/api/admin/cloudflare/config"): ("/api/admin/cloudflare/config", {"mode": "quick"}),
        ("DELETE", "/api/admin/cloudflare/config"): ("/api/admin/cloudflare/config", None),
        ("POST", "/api/admin/cloudflare/install"): ("/api/admin/cloudflare/install", None),
        ("POST", "/api/admin/ngrok/start"): ("/api/admin/ngrok/start", {"port": 8000}),
        ("POST", "/api/admin/cloudflare/start"): ("/api/admin/cloudflare/start", None),
        ("POST", "/api/admin/line/config"): (
            "/api/admin/line/config", {"channel_secret": "s", "channel_access_token": "t"}),
        ("DELETE", "/api/admin/line/config"): ("/api/admin/line/config", None),
        ("PUT", SETTINGS): (SETTINGS, LIMIT_CHANGE),
    },
}
SCOPED_CASES = [(scope, key) for scope, operations in SCOPED.items() for key in operations]


def test_every_classified_operation_is_tested_here():
    """新增需要再次驗證的操作時，也要加進上面的表。"""
    rules = route_security.ROUTES
    fields = {key for key, rule in rules.items() if rule.check == route_security.FIELDS}
    depends = {key for key, rule in rules.items() if rule.check == route_security.DEPENDS}
    assert {key for key, rule in rules.items() if rule.check == route_security.EVERY} == set(EVERY_TIME) - fields - depends
    assert depends <= set(EVERY_TIME)  # 表裡是需要驗證的那一種情況；其他情況在 test_high_impact_policies.py、test_pickup_revocation.py 與 test_pickup_sessions_api.py
    for scope, operations in SCOPED.items():
        assert {key for key, rule in rules.items()
                if rule.check == route_security.SCOPED and rule.scope == scope} == set(operations) - fields


@pytest.fixture
def world(admin, writes, monkeypatch):  # noqa: F811
    """admin 已登入（剛通過登入的兩步驟驗證）。真正的寫入只記下來；帳號檔是真的。"""
    auth.add_account("other", "other-password-1")
    enable("other")
    job = SimpleNamespace(id="job", state="ready", include_sensitive=True, key=b"k" * 32, filename="b.pbbak", key_filename="b.pbkey",
                          public=lambda: {"id": "job"})
    monkeypatch.setattr(app_state.backup_jobs, "ready_for", lambda job_id, owner: job if job_id == "job" else None)
    monkeypatch.setattr(app_state.backup_jobs, "key_for", lambda job_id, owner: job if job_id == "job" else None)
    monkeypatch.setattr(app_state.backup_jobs, "get", lambda job_id, owner: job if job_id == "job" else None)
    monkeypatch.setattr(app_state.backup_jobs, "delete", lambda *args: writes.append("delete-backup") or True)
    monkeypatch.setattr(app_state.backup_jobs, "prepare", lambda *args: writes.append("prepare") or job)
    monkeypatch.setattr(app_state.backup_jobs, "run", lambda job: None)
    monkeypatch.setattr(app_state.runtime_settings, "update", lambda *args, **kw: writes.append("update") or {})
    monkeypatch.setattr(restore_flow, "run_restore", _no_restore)
    monkeypatch.setattr(reset, "_run_reset", _only_note(writes, "reset"))
    monkeypatch.setattr(app_state.restore_jobs, "claim", lambda *args: writes.append("claim") or SimpleNamespace(key=b""))
    monkeypatch.setattr(tunnels, "_wanted", None)  # 其他測試可能留下啟動中的通道
    monkeypatch.setattr(tunnels, "_launch", lambda *args: writes.append("launch") or "https://x.example.com")
    monkeypatch.setattr(tunnels, "save", lambda: None)
    monkeypatch.setattr(tunnels, "_process_recorded", lambda: True)  # 沒有真的寫入，也就沒有記下程序
    monkeypatch.setattr(tunnels, "require_event_mode_available", lambda: None)
    monkeypatch.setattr(tunnels, "open_event_mode", lambda minutes, _approval: writes.append("event mode") or False)
    monkeypatch.setattr(tunnels, "require_exception_start", lambda _confirmed: None)
    monkeypatch.setattr(tunnels, "_end_before_start", lambda _confirmed: None)
    monkeypatch.setattr(tunnels, "require_leftover_state", lambda _confirmed: None)
    monkeypatch.setattr(tunnels, "dismiss_leftovers", lambda _confirmed, permit: auth.commit(permit, lambda: writes.append("dismiss")) or True)
    for name in ("check_open", "check_upgrade", "check_intake", "check_changed"):
        monkeypatch.setattr(pickup_access, name, lambda *_args: None)
    monkeypatch.setattr(pickup_access, "check_revoke", lambda *_args: {})
    monkeypatch.setattr(pickup_access, "check_reissue", lambda *_args: pickup_access.Reissue("photo", "grant", True, None))
    monkeypatch.setattr(pickup_access, "revoke", lambda *_args: writes.append("revoke") or pickup_access.Revoked(1, 0, None, []))
    monkeypatch.setattr(pickup_codes, "reissue", lambda name, *_args: writes.append("reissue") or pickup_access.photo_state(name))
    monkeypatch.setattr(pickup_access, "open_held", lambda *_args: writes.append("open pickups") or 1)
    monkeypatch.setattr(pickup_access, "confirm_upgrade", lambda *_args: writes.append("confirm upgrade") or 1)
    monkeypatch.setattr(pickup_access, "set_unlimited_intake", lambda *_args: writes.append("intake"))
    for name in ("create", "change", "move", "limit"):
        monkeypatch.setattr(pickup_sessions, f"plan_{name}", lambda *_args: pickup_sessions.Plan(pickup_sessions.EVERY_TIME))
        monkeypatch.setattr(pickup_sessions, name, lambda *_args, _name=name: writes.append(f"session {_name}") or 1)
    for check, name in (("plan_revoke", "revoke"), ("check_clock", "confirm_clock")):
        monkeypatch.setattr(pickup_sessions, check, lambda *_args: None)
        monkeypatch.setattr(pickup_sessions, name, lambda *_args, _name=name: writes.append(f"session {_name}") or 1)
    monkeypatch.setattr(pickup_access, "keep_changed_photo", lambda *_args: writes.append("keep photo"))
    monkeypatch.setattr(cloudflared_manager, "install_binary", lambda path, commit: commit(lambda: writes.append("install")) or path)
    monkeypatch.setattr(cloudflared_manager, "binary_version", lambda path: "1")
    admin.writes = writes
    return admin


async def _no_restore(*args):
    return None


def _only_note(writes, name):
    async def run(*args):
        writes.append(name)
        return {}
    return run


def _saved():
    return auth._ACCOUNTS_FILE.read_bytes()


def _run(client, key, table=None, **extra):
    url, body = (table or EVERY_TIME)[key]
    method = key[0]
    body = {**(body or {}), **extra}
    return _send(client, method, url, **body)


def _proof(client, key=None, **options):
    name = "current_password" if key == ("PUT", "/api/admin/accounts/password") else "password"
    return {name: options.get("password", ADMIN), "code": options.get("code") or fresh_totp("admin", client.secret)}


def _verify(client, scope, **options):
    return post(client, STEP_UP, scope=scope, **_proof(client, **options))


def _reason(response):
    return response.status_code, response.json().get("reason")


def _nothing_ran(client, before):
    assert client.writes == [] and _saved() == before
    assert not mfa_tickets._step_ups and not mfa_tickets._enrollments


def _at(monkeypatch, seconds):
    """把單調時鐘往前移；牆上時間不變。"""
    now = mfa_tickets.time.monotonic() + seconds
    monkeypatch.setattr(mfa_tickets, "time", SimpleNamespace(monotonic=lambda: now))


# ── 每次驗證 ──

# 依當下的資料才知道要不要驗證：畫面收到這個回應才詢問密碼，所以不能回「缺少欄位」
ASKS_WHEN_NEEDED = {("POST", f"/api/admin/pickup/{path}") for path in ("sessions", "sessions/change", "move", "limit")}


@pytest.mark.parametrize("key", RUNNABLE)
def test_every_time_operation_needs_password_and_a_new_code(world, key):
    login_code = fresh_totp("admin", world.secret)
    device = _password()
    assert post(device, "/api/auth/mfa/verify", code=login_code).status_code == 200  # 登入用掉這一組
    device.writes, device.secret = world.writes, world.secret
    before = _saved()
    without_code = {name: value for name, value in _proof(world, key, code="-").items() if name != "code"}
    refused = _run(device, key, **without_code)
    assert _reason(refused) == ((400, None) if key in MFA_CHANGES else (403, "step_up_required")), refused.text
    assert _reason(_run(device, key, **_proof(world, key, code=login_code))) == (403, "used_code")
    assert _reason(_run(device, key, **_proof(world, key, code="000"))) == (403, "wrong_code")
    wrong_password = _run(device, key, **_proof(world, key, password="wrong", code="000"))
    assert _reason(wrong_password) == (403, "wrong_password")
    without_proof = _run(device, key)
    if key in ASKS_WHEN_NEEDED:
        assert _reason(without_proof) == (403, "step_up_required")
    else:
        assert without_proof.status_code in (400, 422)
    _nothing_ran(device, before)


@pytest.mark.parametrize("key", RUNNABLE)
def test_one_verification_allows_only_one_request(world, key):
    """通過一次後，同一組驗證碼不能再做同一件事，也不能做別的事；範圍授權不能代替。"""
    proof = _proof(world, key)
    done = _run(world, key, **proof)
    assert done.status_code == 200, done.text
    if not auth.find_account("other").get("mfa"):
        enable("other")  # 剛才被重設了；讓第二次重設有對象
    assert _reason(_run(world, key, **proof)) == (403, "used_code")
    grant(world.cookies["pb_session"])
    world.writes.clear()
    before = _saved()
    for other in RUNNABLE:
        password = {name: value for name, value in _proof(world, other, code="-").items() if name != "code"}
        assert _run(world, other, **password).status_code in (400, 403), other
        assert _reason(_run(world, other, **password, code=proof["code"])) == (403, "used_code"), other
        mfa_limits.clear()  # 這裡檢查的是用過的驗證碼，不是次數限制
    assert world.writes == [] and _saved() == before


@pytest.mark.parametrize("key", [key for key in RUNNABLE if key not in MFA_CHANGES])
def test_recovery_codes_do_not_open_other_operations(world, key):
    """復原碼只能用來登入與變更兩步驟驗證；用在別的地方會被拒絕，也不會被用掉。"""
    left = mfa_accounts.recovery_codes_left("admin")
    password = {name: value for name, value in _proof(world, key, code="-").items() if name != "code"}
    assert _reason(_run(world, key, **password, recovery_code=world.codes[0])) == (403, "step_up_required")
    assert _reason(_run(world, key, **password, code=world.codes[0])) == (403, "wrong_code")
    assert mfa_accounts.recovery_codes_left("admin") == left and world.writes == []


def test_forged_fields_change_nothing(world):
    before = _saved()
    forged = {"verified": True, "step_up": True, "mfa": False, "role": "admin", "is_admin": True, "scope": CONNECTIONS,
              "expires_in": 99999, "guard": "operations"}
    assert _reason(_run(world, ("POST", "/api/admin/backup"), password=ADMIN, **forged)) == (403, "step_up_required")
    assert _reason(_run(world, ("DELETE", "/api/admin/line/config"), SCOPED[CONNECTIONS], **forged)) == (403, "step_up_required")
    assert _reason(_run(world, ("PUT", SETTINGS), password=ADMIN, **forged)) == (403, "step_up_required")
    for scope in ("everything", "download:job", "", None, ["accounts"]):
        assert post(world, STEP_UP, **{**_proof(world, code="1"), "scope": scope}).status_code == 422
    _nothing_ran(world, before)


def test_admin_without_two_step_is_never_downgraded_to_password_only(world):
    """正常不會發生；帳號資料異常時也不能只靠密碼。"""
    with auth.edit_accounts() as edit:
        del edit.find("admin")["mfa"]
        edit.save()
    token = auth.create_session(auth.identity_of(auth.find_account("admin")))
    world.cookies.set("pb_session", token)
    for key in (("POST", "/api/admin/backup"), ("POST", STEP_UP)):
        assert _run(world, key, password=ADMIN).status_code == 403
    assert world.writes == [] and not mfa_tickets._step_ups


def test_wrong_codes_are_limited_like_at_login(world):
    results = [_reason(_verify(world, ACCOUNTS, code="000")) for _ in range(config.MFA_ATTEMPT_LIMIT + 1)]
    assert results[0] == (403, "wrong_code") and results[-1][1] == "paused"
    assert _reason(_verify(world, ACCOUNTS))[1] == "paused"  # 暫停期間正確的也不接受
    assert not mfa_tickets._step_ups


# ── 範圍 ──

@pytest.mark.parametrize("scope, key", SCOPED_CASES)
def test_scoped_operation_needs_its_own_scope(world, scope, key):
    other = CONNECTIONS if scope == ACCOUNTS else ACCOUNTS
    before = _saved()
    refused = _run(world, key, SCOPED[scope])
    assert _reason(refused) == (403, "step_up_required") and refused.json()["scope"] == scope
    grant(world.cookies["pb_session"], other)
    assert _reason(_run(world, key, SCOPED[scope])) == (403, "step_up_required")
    assert world.writes == [] and _saved() == before
    assert _verify(world, scope).json() == {"expires_in": 600}
    done = _run(world, key, SCOPED[scope])
    assert done.status_code == 200, done.text
    assert world.writes or _saved() != before


@pytest.mark.parametrize("scope, key", SCOPED_CASES)
def test_ten_minute_limit_is_exact_and_not_extended_by_use(world, monkeypatch, scope, key):
    assert _verify(world, scope).status_code == 200
    start = mfa_tickets._step_ups[world.cookies["pb_session"], scope].expires_at - 600
    clock = SimpleNamespace(monotonic=lambda: start + 599.9)
    monkeypatch.setattr(mfa_tickets, "time", clock)
    assert _run(world, key, SCOPED[scope]).status_code == 200  # 期限內
    clock.monotonic = lambda: start + 600
    world.writes.clear()
    before = _saved()
    assert _reason(_run(world, key, SCOPED[scope])) == (403, "step_up_required")  # 剛才使用過也不延長
    assert world.writes == [] and _saved() == before


def test_changing_the_host_clock_does_not_extend_the_limit(world, monkeypatch):
    assert _verify(world, CONNECTIONS).status_code == 200
    _at(monkeypatch, 601)
    monkeypatch.setattr(auth, "datetime", SimpleNamespace(now=lambda: auth._sessions[world.cookies["pb_session"]]["created_at"]))
    assert _reason(_run(world, ("DELETE", "/api/admin/line/config"), SCOPED[CONNECTIONS])) == (403, "step_up_required")


def test_tabs_share_the_login_but_devices_do_not(world):
    assert _verify(world, ACCOUNTS).status_code == 200
    tab, device = _same_browser(world), _sign_in("admin", ADMIN, world.secret)
    assert _reason(_run(device, ("POST", "/api/admin/accounts"), SCOPED[ACCOUNTS])) == (403, "step_up_required")
    assert _run(tab, ("POST", "/api/admin/accounts"), SCOPED[ACCOUNTS]).status_code == 200


def test_a_step_up_cannot_be_moved_to_another_login(world):
    """登入憑證相同但帳號或版本不同時不算：授權記的是完整的身分。"""
    token = world.cookies["pb_session"]
    grant(token)
    identity = auth.session_identity(token)
    assert mfa_tickets.step_up(token, ACCOUNTS, identity)
    for other in (identity._replace(username="other"), identity._replace(user_id="x"),
                  identity._replace(auth_version=identity.auth_version + 1)):
        assert mfa_tickets.step_up(token, ACCOUNTS, other) is None
    assert mfa_tickets.step_up("another-session", ACCOUNTS, identity) is None


# ── 系統參數：依送出的欄位 ──

def test_settings_use_the_strictest_class_of_the_fields_sent(world):
    grant(world.cookies["pb_session"], CONNECTIONS)
    mixed = {**ACCESS_CHANGE["values"], **LIMIT_CHANGE["values"]}
    assert _send(world, "PUT", SETTINGS, values=mixed).status_code == 400  # 有防護參數的授權也不夠
    assert _reason(_send(world, "PUT", SETTINGS, values=mixed, password=ADMIN)) == (403, "step_up_required")
    assert world.writes == []
    assert _send(world, "PUT", SETTINGS, values=mixed, **_proof(world)).status_code == 200
    mfa_tickets.forget_session(world.cookies["pb_session"])
    assert _send(world, "PUT", SETTINGS, values={"log_level": "INFO"}).status_code == 200  # 維運參數只需要是 admin
    assert _reason(_send(world, "PUT", SETTINGS, values={"log_level": "INFO", **LIMIT_CHANGE["values"]})) == (
        403, "step_up_required")


def test_unknown_or_invalid_settings_are_refused_before_a_code_is_used(admin):  # noqa: F811
    grant(admin.cookies["pb_session"])
    before = dict(app_state.runtime_settings._values)
    assert _send(admin, "PUT", SETTINGS, values={"made_up": 1}).status_code == 400
    proof = _proof(admin)
    for values in ({"made_up": 1}, {"csrf_trusted_origins": ["not a url"]}, {"cors_origins": 5, "made_up": 1}):
        assert _reason(_send(admin, "PUT", SETTINGS, values=values, **proof)) == (400, None)
    assert dict(app_state.runtime_settings._values) == before
    assert _verify(admin, ACCOUNTS, code=proof["code"]).status_code == 200  # 驗證碼還沒有被用掉


# ── 子帳號 ──

def test_step_up_gives_a_sub_account_nothing_new(world, staff):  # noqa: F811
    staff.writes = world.writes
    proof = {"password": STAFF, "code": fresh_totp("staff", staff.secret)}
    assert post(staff, STEP_UP, scope=ACCOUNTS, **proof).status_code == 403
    grant(staff.cookies["pb_session"])  # 即使有授權紀錄，權限仍然另外檢查
    before = _saved()
    for scope, key in SCOPED_CASES:
        response = _run(staff, key, SCOPED[scope], **proof)
        assert response.status_code == 403 and "僅 admin" in response.json()["detail"], key
    for key in RUNNABLE:
        if route_security.ROUTES[key].access == route_security.ADMIN:
            assert "僅 admin" in _run(staff, key, **proof).json()["detail"], key
    someone_else = _run(staff, ("PUT", "/api/admin/accounts/password"), current_password=STAFF, code=proof["code"])
    assert someone_else.status_code == 403 and "只能修改自己的密碼" in someone_else.text
    assert world.writes == [] and _saved() == before


def test_sub_account_without_two_step_confirms_with_the_password_every_time(world):
    client = _password("staff", STAFF)
    delete = ("POST", "/api/admin/incoming/delete")
    grant(client.cookies["pb_session"])  # 範圍授權不能代替
    assert _run(client, delete).status_code == 422
    assert _run(client, delete, password="wrong").status_code == 403
    assert world.writes == []
    assert _run(client, delete, password=STAFF).status_code == 200
    assert _run(client, delete).status_code == 422  # 上一次的密碼不算
    own = {"username": "staff", "new_password": "changed-password-1"}
    assert _send(client, "PUT", "/api/admin/accounts/password", current_password=STAFF, **own).status_code == 200


def test_sub_account_with_two_step_needs_the_code(world, staff):  # noqa: F811
    delete = ("POST", "/api/admin/incoming/delete")
    assert _reason(_run(staff, delete, password=STAFF)) == (403, "step_up_required")
    assert world.writes == []
    assert _run(staff, delete, password=STAFF, code=fresh_totp("staff", staff.secret)).status_code == 200


# ── 撤銷 ──

def _expire_session(client):
    session = auth._sessions[client.cookies["pb_session"]]
    session["created_at"] -= timedelta(days=30)


REVOCATIONS = {
    "logout": lambda c: _log_out(c)(),
    "session-expired": _expire_session,
    "password-changed": lambda c: auth.change_password("admin", "changed-password-1"),
    "phone-replaced": lambda c: enable("admin"),
    "server-reset": lambda c: mfa_accounts.reset_from_server("admin"),
    "account-recreated": lambda c: (auth.delete_account("staff"), auth.add_account("staff", STAFF)),
    "restored": lambda c: restore_flow._reload_state_after_restore(),
    "restarted": lambda c: (auth._sessions.clear(), mfa_tickets.clear()),
}


@pytest.mark.parametrize("event", list(REVOCATIONS))
def test_step_up_ends_with_the_login(world, monkeypatch, event):
    monkeypatch.setattr(restore_flow, "_ensure_storage_dirs", lambda: None)
    name = "staff" if event == "account-recreated" else "admin"
    client = _password("staff", STAFF) if name == "staff" else world
    token = client.cookies["pb_session"]
    grant(token)
    identity = auth.session_identity(token)
    mfa_tickets.allow_download(token, "job", identity)
    permit = step_up.ScopePermit(token, CONNECTIONS)
    REVOCATIONS[event](client)
    if event == "phone-replaced":
        assert auth.find_account("admin")["mfa"]
    with pytest.raises((auth.SessionRevokedError, mfa_tickets.MfaError)):
        permit.check()  # 進行中的操作也不能提交
    with pytest.raises((auth.SessionRevokedError, mfa_tickets.MfaError)):
        step_up.ScopePermit(token, CONNECTIONS)
    assert _send(client, "DELETE", "/api/admin/line/config").status_code == 401
    assert client.get("/api/admin/backup/job/download").status_code == 401
    new = auth.create_session(auth.identity_of(auth.find_account(name)))
    assert mfa_tickets.step_up(new, CONNECTIONS, auth.session_identity(new)) is None
    assert world.writes == []


def test_signing_in_again_does_not_bring_the_step_up_back(world):
    assert _verify(world, ACCOUNTS).status_code == 200
    _log_out(world)()
    again = _sign_in("admin", ADMIN, world.secret)
    assert _reason(_run(again, ("POST", "/api/admin/accounts"), SCOPED[ACCOUNTS])) == (403, "step_up_required")


# ── 競爭條件 ──

def test_logout_while_verifying_leaves_no_step_up(world, monkeypatch):
    """密碼與驗證碼都正確，但在寫入授權之前登出：沒有授權，驗證碼也沒有被用掉。"""
    proof = _proof(world)
    before = _saved()
    gate = Gate(monkeypatch, account_lock, "acquire")
    refused = interrupt(gate, lambda: post(world, STEP_UP, scope=ACCOUNTS, **proof), _log_out(world))
    assert refused.status_code == 401
    assert not mfa_tickets._step_ups and _saved() == before


@pytest.mark.parametrize("meanwhile, expected", [
    ("expires", (403, "step_up_required")), ("replaced", (403, "step_up_required")), ("logout", (401, None)),
])
def test_step_up_that_ends_during_the_line_check_stops_the_save(world, monkeypatch, meanwhile, expected):
    """向 LINE 確認憑證要等幾秒：等待期間授權過期、重新驗證或登出，都不能儲存。"""
    token = world.cookies["pb_session"]
    grant(token)
    act = {"expires": lambda: _at(monkeypatch, 601), "replaced": lambda: mfa_tickets.forget_session(token),
           "logout": _log_out(world)}[meanwhile]
    gate = Gate(monkeypatch, line_bot, "check_access_token")
    refused = interrupt(gate, lambda: _run(world, ("POST", "/api/admin/line/config"), SCOPED[CONNECTIONS]), act)
    assert _reason(refused) == expected and world.writes == []


@pytest.mark.parametrize("meanwhile", ["expires", "logout"])
def test_step_up_that_ends_during_the_cloudflared_download_keeps_the_old_file(admin, monkeypatch, tmp_path, meanwhile):  # noqa: F811
    from test_cloudflare_tunnel import InstallBinaryTests
    payload, target = b"new program", tmp_path / "bin" / cloudflared_manager._exe_name()
    target.parent.mkdir()
    target.write_bytes(b"old program")
    monkeypatch.setattr(config, "CLOUDFLARED_BIN_DIR", target.parent)
    monkeypatch.setattr(cloudflared_manager, "download_asset_name", lambda: "cloudflared-linux-amd64")
    fake = InstallBinaryTests().fake_urlopen(payload, "sha256:" + hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(cloudflared_manager.urllib.request, "urlopen", fake)
    grant(admin.cookies["pb_session"])
    gate = Gate(monkeypatch, cloudflared_manager.os, "chmod")  # 下載並驗證完成，還沒換上
    act = _log_out(admin) if meanwhile == "logout" else lambda: _at(monkeypatch, 601)
    refused = interrupt(gate, lambda: post(admin, "/api/admin/cloudflare/install"), act)
    assert refused.status_code == (401 if meanwhile == "logout" else 403)
    assert target.read_bytes() == b"old program" and [path.name for path in target.parent.iterdir()] == [target.name]


def _together(monkeypatch, *requests):
    """所有請求都通過前面的檢查，才一起搶帳號鎖。"""
    real, barrier, count = account_lock.acquire, threading.Barrier(len(requests)), threading.local()

    def acquire(*args):
        if not getattr(count, "seen", False):
            count.seen = True
            barrier.wait(WAIT)
        return real(*args)

    monkeypatch.setattr(account_lock, "acquire", acquire)
    with ThreadPoolExecutor(len(requests)) as pool:
        return [job.result(WAIT) for job in [pool.submit(request) for request in requests]]


def test_one_code_in_parallel_verifies_only_one_scope(world, monkeypatch):
    proof = _proof(world)
    tabs = _same_browser(world), _same_browser(world)
    results = _together(
        monkeypatch, lambda: post(tabs[0], STEP_UP, scope=ACCOUNTS, **proof),
        lambda: post(tabs[1], STEP_UP, scope=CONNECTIONS, **proof),
    )
    assert sorted(map(_reason, results), key=str) == [(200, None), (403, "used_code")]
    assert len(mfa_tickets._step_ups) == 1


def test_one_code_in_parallel_runs_only_one_operation(world):
    proof = _proof(world)
    clients = [_same_browser(world) for _ in range(4)]
    barrier = threading.Barrier(len(clients))

    def clear(client):
        token = client.get("/api/auth/csrf").json()["token"]
        barrier.wait(WAIT)
        return client.request("DELETE", "/api/admin/incoming", json=proof, headers={"X-CSRF-Token": token})

    with ThreadPoolExecutor(len(clients)) as pool:
        results = list(pool.map(clear, clients))
    assert sorted(response.status_code for response in results) == [200, 403, 403, 403]
    assert world.writes == ["delete_photos"]


# ── 備份與解密金鑰 ──

DOWNLOAD = "/api/admin/backup/job/download"


@pytest.fixture(params=[False, True], ids=["event-data", "full-system"])
def backup_file(request, world, monkeypatch, tmp_path):
    """兩種備份的下載規則相同。"""
    path = tmp_path / "b.pbbak"
    path.write_bytes(b"encrypted")
    job = app_state.backup_jobs.ready_for("job", "admin")
    job.path, job.include_sensitive = path, request.param
    monkeypatch.setattr(app_state.backup_jobs, "begin_download", lambda job: True)
    monkeypatch.setattr(app_state.backup_jobs, "end_download", lambda job: None)
    return job


def test_download_is_allowed_once_for_the_login_that_verified(world, backup_file):
    device = _sign_in("admin", ADMIN, world.secret)
    grant(world.cookies["pb_session"])  # 範圍授權不能代替
    assert _reason(world.get(DOWNLOAD)) == (403, "step_up_required")
    assert post(world, DOWNLOAD, **_proof(world)).json() == {"expires_in": 60}
    assert _reason(device.get(DOWNLOAD)) == (403, "step_up_required")
    done = world.get(DOWNLOAD)
    assert done.content == b"encrypted" and "no-store" in done.headers["cache-control"]
    assert _reason(world.get(DOWNLOAD)) == (403, "step_up_required")


def test_download_permission_expires_and_fits_one_backup(world, backup_file, monkeypatch):
    token = world.cookies["pb_session"]
    mfa_tickets.allow_download(token, "another-job", auth.session_identity(token))
    assert _reason(world.get(DOWNLOAD)) == (403, "step_up_required")
    assert post(world, DOWNLOAD, **_proof(world)).status_code == 200
    _at(monkeypatch, 61)
    assert _reason(world.get(DOWNLOAD)) == (403, "step_up_required")


def test_two_downloads_at_once_use_the_permission_once(world, backup_file):
    assert post(world, DOWNLOAD, **_proof(world)).status_code == 200
    tabs, barrier = [_same_browser(world) for _ in range(2)], threading.Barrier(2)

    def download(tab):
        barrier.wait(WAIT)
        return tab.get(DOWNLOAD).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(download, tabs)) == [200, 403]


def test_key_is_only_given_after_verification(world):
    url = "/api/admin/backup/job/key"
    assert world.get(url).status_code in (404, 405)  # 舊的下載網址不再存在
    grant(world.cookies["pb_session"])
    refused = post(world, url, password=ADMIN)
    assert _reason(refused) == (403, "step_up_required") and b"k" * 16 not in refused.content
    done = post(world, url, **_proof(world))
    assert done.status_code == 200 and "no-store" in done.headers["cache-control"]
    assert post(world, "/api/admin/backup/gone/key", **_proof(world)).status_code == 404


def test_logout_while_the_key_is_being_released_stops_it(world, monkeypatch):
    proof = _proof(world)
    gate = Gate(monkeypatch, account_lock, "acquire", 2)  # 第一次用掉驗證碼，第二次才是取出金鑰
    refused = interrupt(gate, lambda: post(world, "/api/admin/backup/job/key", **proof), _log_out(world))
    assert refused.status_code == 401 and "key" not in refused.json()


# ── 不破壞 PR 1 的換機規則 ──

def test_last_recovery_code_still_replaces_the_phone(accounts):  # noqa: F811
    client = _password()
    _, codes = finish_admin_setup(client)
    with auth.edit_accounts() as edit:
        account = edit.find("admin")
        account["mfa"]["recovery"] = account["mfa"]["recovery"][:1]
        edit.save()
    phone_lost = _password()
    assert post(phone_lost, "/api/auth/mfa/verify", recovery_code=codes[0]).status_code == 200
    assert mfa_accounts.recovery_codes_left("admin") == 0
    # 換手機的特別授權不能用來做別的事，也不算再次驗證
    assert _reason(post(phone_lost, STEP_UP, scope=ACCOUNTS, password=ADMIN)) == (403, "step_up_required")
    assert post(phone_lost, f"{MFA}/recovery-codes", password=ADMIN).status_code == 400
    assert post(phone_lost, f"{MFA}/enroll", password=ADMIN).status_code == 200


# ── 秘密不外流 ──

def test_no_route_takes_a_secret_in_the_address():
    from app import main
    for route in main.app.router.routes:
        dependant = getattr(route, "dependant", None)
        names = {param.name for param in dependant.query_params + dependant.path_params} if dependant else set()
        secret = {name for name in names if re.search("password|otp|recovery|secret|token", name)}
        assert not secret, route.path
        # 取件碼是公開網址的一部分；後台與登入沒有任何名為 code 的網址參數
        assert "code" not in names or not route.path.startswith(("/api/admin", "/api/auth")), route.path


def test_logs_audit_and_errors_never_repeat_the_password_or_code(world, caplog, monkeypatch):
    entries = []
    record = app_state.audit_log.record
    monkeypatch.setattr(app_state.audit_log, "record", lambda **values: entries.append(values) or record(**values))
    code, wrong = fresh_totp("admin", world.secret), "918273"
    answers = [
        _verify(world, ACCOUNTS, password="not-the-password-77", code=wrong),
        _verify(world, ACCOUNTS, code=wrong), _verify(world, ACCOUNTS, code=code), _verify(world, ACCOUNTS, code=code),
        _run(world, ("POST", "/api/admin/backup"), password=ADMIN, code=world.codes[0]),
        post(world, STEP_UP, scope=ACCOUNTS, password=ADMIN, code=[wrong]),
        _run(world, ("DELETE", "/api/admin/incoming"), **_proof(world)),
    ]
    assert [answer.status_code for answer in answers] == [403, 403, 200, 403, 403, 422, 200]
    text = caplog.text + json.dumps(entries, ensure_ascii=False, default=str) + "".join(
        answer.text + str(answer.url) for answer in answers)
    assert any(entry["action"] == "再次驗證" for entry in entries)  # 有留下紀錄
    for secret in ("not-the-password-77", ADMIN, wrong, code, world.codes[0], world.secret.replace(" ", "")):
        assert secret not in text


def test_answers_are_not_stored_and_need_csrf(world):
    assert "no-store" in _verify(world, ACCOUNTS).headers["cache-control"]
    refused = world.post(STEP_UP, json={"scope": CONNECTIONS, **_proof(world)})
    assert refused.status_code == 403 and "CSRF" in refused.text
    foreign = world.post(STEP_UP, json={"scope": CONNECTIONS, **_proof(world)}, headers={
        "X-CSRF-Token": world.get("/api/auth/csrf").json()["token"], "Origin": "https://evil.example.com"})
    assert foreign.status_code == 403
    assert (world.cookies["pb_session"], CONNECTIONS) not in mfa_tickets._step_ups
