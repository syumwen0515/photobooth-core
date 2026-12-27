"""兩步驟驗證的網頁 API：首次設定、登入、更換、關閉、重設、撤銷與異常時的行為。"""
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import (
    account_lock, app_state, auth, config, hash_queue, main, master_key, mfa_accounts, mfa_codes, mfa_limits, mfa_tickets,
    private_dir, rate_limits, web,
)
from mfa_helpers import enable, finish_admin_setup, fresh_totp, post, totp

ADMIN, STAFF = "admin-password-1", "staff-password-1"
MFA = "/api/admin/mfa"


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json")
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    monkeypatch.setattr(config, "MFA_CODE_HASH_ITERATIONS", 1000)  # 正式強度由 test_mfa_core.py 檢查
    master_key.prepare()
    for store in (auth._sessions, auth._failed_logins, rate_limits.login_request_log):
        store.clear()
    monkeypatch.setattr(rate_limits, "check_login_rate_limit", lambda ip: True)
    auth.add_account("admin", ADMIN)
    auth.add_account("staff", STAFF)
    yield
    auth._sessions.clear()


def _client(ip="198.51.100.7") -> TestClient:
    return TestClient(main.app, client=(ip, 1234), raise_server_exceptions=False)


def _password(username="admin", password=ADMIN, **options) -> TestClient:
    client = _client(**options)
    response = post(client, "/api/auth/login", username=username, password=password)
    assert response.status_code == 200, response.text
    client.login = response.json()
    return client


def _signed_in(client) -> bool:
    return client.get("/api/auth/me").status_code == 200


def _sign_in(username, password, secret) -> TestClient:
    client = _password(username, password)
    response = post(client, "/api/auth/mfa/verify", code=fresh_totp(username, secret))
    assert response.status_code == 200, response.text
    return client


@pytest.fixture
def admin(accounts):
    client = _password()
    client.secret, client.codes = finish_admin_setup(client)
    return client


@pytest.fixture
def staff(accounts):
    secret, codes = enable("staff")
    client = _sign_in("staff", STAFF, secret)
    client.secret, client.codes = secret, codes
    return client


# ── 首次設定 ──

def test_password_alone_gives_admin_nothing(accounts):
    client = _password()
    assert client.login == {"message": "請繼續第二步", "mfa": "setup_code"}
    assert "pb_session" not in client.cookies
    assert post(client, "/api/auth/mfa/setup").status_code == 401
    assert post(client, "/api/auth/mfa/setup/confirm", code="123456").status_code == 401
    assert post(client, "/api/auth/mfa/verify", code="123456").status_code == 401


def test_setup_ticket_opens_nothing_else(accounts):
    client = _password()
    assert post(client, "/api/auth/mfa/setup-code", code=mfa_accounts.create_setup_code()).status_code == 200
    assert client.get("/api/auth/mfa/stage").json() == {"stage": "setup"}
    assert not _signed_in(client)
    assert client.get("/api/admin/accounts").status_code == 401
    assert client.get("/admin", follow_redirects=False).status_code == 302
    assert client.get("/static/incoming/x.jpg").status_code == 401
    with pytest.raises(Exception), client.websocket_connect("/ws/photos"):
        pass
    first = post(client, "/api/auth/mfa/setup").json()
    assert post(client, "/api/auth/mfa/setup").json() == first  # 重新整理時仍是同一組，手機不必重掃
    assert not mfa_accounts.is_enabled("admin")
    assert post(client, "/api/auth/mfa/setup/confirm", code="000000").status_code == 403
    assert not mfa_accounts.is_enabled("admin") and not _signed_in(client)
    done = post(client, "/api/auth/mfa/setup/confirm", code=totp(first["secret"]))
    assert len(done.json()["recovery_codes"]) == 10 and _signed_in(client)
    assert client.get("/api/auth/mfa/stage").json() == {"stage": None}


def test_setup_code_is_single_use_and_bound_to_the_account_version(accounts):
    code = mfa_accounts.create_setup_code()
    used = _password()
    assert post(used, "/api/auth/mfa/setup-code", code=code).status_code == 200
    again = _password(ip="198.51.100.8")
    assert post(again, "/api/auth/mfa/setup-code", code=code).json()["reason"] == "no_setup_code"
    code = mfa_accounts.create_setup_code()
    auth.change_password("admin", ADMIN)
    assert post(_password(), "/api/auth/mfa/setup-code", code=code).json()["reason"] == "no_setup_code"


def test_new_setup_code_replaces_the_old_one_and_expires(accounts, monkeypatch):
    old, new = mfa_accounts.create_setup_code(), mfa_accounts.create_setup_code()
    client = _password()
    assert post(client, "/api/auth/mfa/setup-code", code=old).json()["reason"] == "wrong_code"
    path = private_dir.path() / config.MFA_SETUP_CODE_FILE_NAME
    assert new.replace("-", "") not in path.read_text(encoding="utf-8")
    now = time.time()
    monkeypatch.setattr(mfa_accounts.time, "time", lambda: now + config.MFA_SETUP_SECONDS + 1)
    with pytest.raises(mfa_accounts.MfaError) as refused:
        mfa_accounts.use_setup_code(auth.identity_of(auth.find_account("admin")), new, "ip")
    assert refused.value.reason == "no_setup_code"


def test_setup_code_is_void_after_twenty_wrong_tries(accounts):
    code = mfa_accounts.create_setup_code()
    path = private_dir.path() / config.MFA_SETUP_CODE_FILE_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    data["failures"] = config.MFA_SETUP_CODE_TOTAL_LIMIT - 1
    private_dir.replace_file(path.name, json.dumps(data).encode(), "測試")
    client = _password()
    assert post(client, "/api/auth/mfa/setup-code", code="0" * 12).json()["reason"] == "wrong_code"
    assert not path.exists()
    assert post(client, "/api/auth/mfa/setup-code", code=code).json()["reason"] == "no_setup_code"


def test_setup_code_used_at_the_same_time_works_once(accounts):
    code = mfa_accounts.create_setup_code()
    identity = auth.identity_of(auth.find_account("admin"))

    def use(number):
        try:
            mfa_accounts.use_setup_code(identity, code, f"ip-{number}")
            return True
        except mfa_accounts.MfaError:
            return False

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(use, range(4))) == [False, False, False, True]


def test_no_api_creates_a_setup_code(admin):
    before = set(private_dir.path().iterdir())
    for route in main.app.router.routes:
        if "setup" in getattr(route, "path", ""):
            assert route.path.startswith("/api/auth/mfa/")
    assert set(private_dir.path().iterdir()) == before


# ── 登入 ──

def test_sign_in_with_code_then_the_same_code_is_refused(admin):
    code = fresh_totp("admin", admin.secret)
    client = _password()
    assert client.login["mfa"] == "code"
    assert post(client, "/api/auth/mfa/verify", code=code).status_code == 200 and _signed_in(client)
    other = _password()
    refused = post(other, "/api/auth/mfa/verify", code=code)
    assert refused.status_code == 403 and refused.json()["reason"] == "used_code" and not _signed_in(other)


def test_same_code_in_parallel_works_once(admin):
    code = fresh_totp("admin", admin.secret)
    identity = auth.identity_of(auth.find_account("admin"))

    def use(number):
        try:
            mfa_accounts.verify_totp(identity, code, f"ip-{number}")
            return True
        except mfa_accounts.MfaError:
            return False

    with ThreadPoolExecutor(6) as pool:
        assert sum(pool.map(use, range(6))) == 1


def test_same_recovery_code_in_parallel_works_once(staff):
    identity = auth.identity_of(auth.find_account("staff"))

    def use(number):
        try:
            mfa_accounts.use_recovery_code(identity, staff.codes[0], f"ip-{number}")
            return True
        except mfa_accounts.MfaError:
            return False

    with ThreadPoolExecutor(3) as pool:
        assert sum(pool.map(use, range(3))) == 1


def test_accounts_without_mfa_sign_in_as_before(accounts):
    client = _password("staff", STAFF)
    assert client.login == {"message": "登入成功", "username": "staff"} and _signed_in(client)


def test_paused_codes_still_allow_a_recovery_code(staff):
    client = _password("staff", STAFF)
    for _ in range(config.MFA_ATTEMPT_LIMIT):
        assert post(client, "/api/auth/mfa/verify", code="000000").status_code == 403
    paused = post(client, "/api/auth/mfa/verify", code=fresh_totp("staff", staff.secret))
    assert paused.status_code == 429 and paused.json()["reason"] == "paused"
    assert post(client, "/api/auth/mfa/verify", recovery_code=staff.codes[1]).status_code == 200


def test_login_ticket_dies_when_the_password_changes(staff):
    client = _password("staff", STAFF)
    auth.change_password("staff", "another-password-1")
    refused = post(client, "/api/auth/mfa/verify", code=fresh_totp("staff", staff.secret))
    assert refused.status_code == 401 and refused.json()["reason"] == "expired"


def test_login_ticket_expires_and_can_be_cancelled(staff, monkeypatch):
    client = _password("staff", STAFF)
    assert post(client, "/api/auth/mfa/cancel").status_code == 200
    assert client.get("/api/auth/mfa/stage").json() == {"stage": None}
    client = _password("staff", STAFF)
    now = time.monotonic()
    monkeypatch.setattr(mfa_tickets.time, "monotonic", lambda: now + config.MFA_PENDING_SECONDS + 1)
    assert client.get("/api/auth/mfa/stage").json() == {"stage": None}


# ── 復原碼與更換手機 ──

def _use_all_but_one_recovery_code(username):
    with auth.edit_accounts() as edit:
        for record in edit.find(username)["mfa"]["recovery"][:-1]:
            record["used_at"] = 1
        edit.save()


def test_last_recovery_code_is_enough_to_change_the_phone(admin):
    _use_all_but_one_recovery_code("admin")
    client = _password()
    assert post(client, "/api/auth/mfa/verify", recovery_code=admin.codes[-1]).json()["used_recovery_code"]
    status = client.get(MFA).json()
    assert status["recovery_codes_left"] == 0 and status["can_replace_without_code"] and status["low_recovery_codes"]
    # 密碼仍然必要；放棄後再開始不會卡住
    assert post(client, f"{MFA}/enroll", password="wrong").status_code == 403
    post(client, f"{MFA}/enroll", password=ADMIN)
    setup = post(client, f"{MFA}/enroll", password=ADMIN).json()
    confirmed = post(client, f"{MFA}/enroll/confirm", code=totp(setup["secret"]))
    assert len(confirmed.json()["recovery_codes"]) == 10
    status = client.get(MFA).json()  # 目前的瀏覽器換成新的登入
    assert status["recovery_codes_left"] == 10 and not status["can_replace_without_code"]
    assert not _signed_in(admin)  # 其他登入失效
    assert post(client, f"{MFA}/enroll", password=ADMIN).status_code == 400  # 授權只能用一次


def test_replacement_grant_allows_nothing_else(staff):
    client = _password("staff", STAFF)
    post(client, "/api/auth/mfa/verify", recovery_code=staff.codes[0])
    assert client.get(MFA).json()["can_replace_without_code"]
    assert post(client, f"{MFA}/disable", password=STAFF).status_code == 400
    assert post(client, f"{MFA}/recovery-codes", password=STAFF).status_code == 400
    assert mfa_accounts.is_enabled("staff")
    # 綁定這一次登入：同一帳號的其他登入不能借用
    assert not staff.get(MFA).json()["can_replace_without_code"]
    assert post(staff, f"{MFA}/enroll", password=STAFF).status_code == 400


def test_replacement_grant_expires(staff, monkeypatch):
    client = _password("staff", STAFF)
    post(client, "/api/auth/mfa/verify", recovery_code=staff.codes[0])
    now = time.monotonic()
    monkeypatch.setattr(mfa_tickets.time, "monotonic", lambda: now + config.MFA_RECOVERY_GRANT_SECONDS + 1)
    assert not client.get(MFA).json()["can_replace_without_code"]


def test_replacing_the_phone_needs_a_code_and_revokes_the_old_one(staff):
    assert post(staff, f"{MFA}/enroll", password=STAFF).status_code == 400
    setup = post(staff, f"{MFA}/enroll", password=STAFF, code=fresh_totp("staff", staff.secret)).json()
    assert mfa_codes.secret_text(master_key.decrypt(
        auth.find_account("staff")["mfa"]["secret"], auth.find_account("staff")["user_id"])) == staff.secret
    assert post(staff, f"{MFA}/enroll/confirm", code=totp(setup["secret"])).status_code == 200
    client = _password("staff", STAFF)
    assert post(client, "/api/auth/mfa/verify", code=totp(staff.secret)).status_code == 403
    assert post(client, "/api/auth/mfa/verify", recovery_code=staff.codes[2]).status_code == 403


def test_sub_account_turns_mfa_on_and_off(accounts):
    client = _password("staff", STAFF)
    setup = post(client, f"{MFA}/enroll", password=STAFF).json()
    post(client, f"{MFA}/enroll/confirm", code=totp(setup["secret"]))
    assert client.get(MFA).json()["enabled"]
    assert post(client, f"{MFA}/disable", password=STAFF, code="000000").status_code == 403
    assert post(client, f"{MFA}/disable", password=STAFF, code=fresh_totp("staff", setup["secret"])).status_code == 200
    assert not _signed_in(client)
    assert "mfa" not in _password("staff", STAFF).login


def test_new_recovery_codes_replace_the_old_ones(staff):
    new = post(staff, f"{MFA}/recovery-codes", password=STAFF, code=fresh_totp("staff", staff.secret)).json()["recovery_codes"]
    assert _signed_in(staff)  # 重新產生復原碼不會登出
    client = _password("staff", STAFF)
    assert post(client, "/api/auth/mfa/verify", recovery_code=staff.codes[0]).status_code == 403
    assert post(client, "/api/auth/mfa/verify", recovery_code=new[0]).status_code == 200


# ── 權限 ──

def test_only_admin_resets_others_and_needs_a_second_factor(admin, staff):
    assert post(staff, f"{MFA}/reset", username="admin", password=STAFF, recovery_code=staff.codes[0]).status_code == 403
    assert post(admin, f"{MFA}/reset", username="staff", password=ADMIN).status_code == 400
    assert post(admin, f"{MFA}/reset", username="staff", password=ADMIN, code="000000").status_code == 403
    assert mfa_accounts.is_enabled("staff") and _signed_in(staff)
    done = post(admin, f"{MFA}/reset", username="staff", password=ADMIN, code=fresh_totp("admin", admin.secret))
    assert done.status_code == 200 and not mfa_accounts.is_enabled("staff") and not _signed_in(staff)


def test_admin_cannot_turn_off_or_reset_itself(admin):
    code = fresh_totp("admin", admin.secret)
    assert post(admin, f"{MFA}/disable", password=ADMIN, code=code).status_code == 403
    assert post(admin, f"{MFA}/reset", username="admin", password=ADMIN, code=code).status_code == 403
    assert mfa_accounts.is_enabled("admin")


def test_only_admin_sees_who_has_mfa(admin, staff):
    assert admin.get("/api/admin/accounts").json()["mfa_enabled"] == ["admin", "staff"]
    assert "mfa_enabled" not in staff.get("/api/admin/accounts").json()
    for number in range(config.MFA_TOTP_ACCOUNT_LIMIT):
        mfa_limits.record_failure(mfa_limits.TOTP, "x", f"ip-{number}", "admin")
    assert [alert["username"] for alert in admin.get(MFA).json()["alerts"]] == ["admin"]
    assert staff.get(MFA).json()["alerts"] == []


# ── 撤銷 ──

@pytest.mark.parametrize("change", [
    lambda: auth.change_password("staff", "another-password-1"),
    lambda: enable("staff"),
    lambda: mfa_accounts.disable(auth.identity_of(auth.find_account("staff"))),
    lambda: mfa_accounts.reset("staff", auth.SessionPermit(auth.create_session("admin"))),
    lambda: mfa_accounts.reset_from_server("staff"),
    lambda: auth.delete_account("staff"),
], ids=["password", "replace", "disable", "admin-reset", "server-reset", "delete"])
def test_every_account_change_ends_old_sessions(staff, change, monkeypatch):
    # 只靠版本比對：清除記憶體裡的登入不算數，其他程序做的變更清不到
    monkeypatch.setattr(auth, "destroy_user_sessions", lambda username: None)
    assert _signed_in(staff)
    change()
    assert staff.get("/api/admin/accounts").status_code == 401
    assert staff.get("/admin", follow_redirects=False).status_code == 302


def test_deleted_and_recreated_account_does_not_revive_a_session(accounts, monkeypatch):
    monkeypatch.setattr(auth, "destroy_user_sessions", lambda username: None)
    client = _password("staff", STAFF)
    auth.delete_account("staff")
    auth.add_account("staff", STAFF)
    assert not _signed_in(client)


def test_a_session_revoked_during_password_check_cannot_change_anything(admin, monkeypatch):
    """密碼驗證很久：這段期間登入被撤銷，後面的寫入不能執行。"""
    real = web.confirm_password

    async def revoked_meanwhile(username, password):
        await real(username, password)
        with auth.edit_accounts() as edit:  # 另一個程序重設了 admin
            auth.bump_version(edit.find("admin"))
            edit.save()

    monkeypatch.setattr(web, "confirm_password", revoked_meanwhile)
    changed = []
    monkeypatch.setattr(app_state.runtime_settings, "update", lambda *a, **k: changed.append("settings") or {})
    monkeypatch.setattr(app_state.backup_jobs, "prepare", lambda *a, **k: changed.append("backup"))
    monkeypatch.setattr("app.ngrok_policy.save_policy_text", lambda *a, **k: changed.append("policy"))
    monkeypatch.setattr("app.routes.reset._run_reset", lambda *a, **k: changed.append("reset"))
    monkeypatch.setattr("app.photo_library.delete_photos", lambda paths: changed.append("photos") or ([], []))
    token = admin.get("/api/auth/csrf").json()["token"]
    session = admin.cookies["pb_session"]
    requests = (
        ("PUT", "/api/admin/system-settings", {"values": {"admin_allowed_networks": []}, "password": ADMIN}),
        ("POST", "/api/admin/backup", {"password": ADMIN, "include_sensitive": True}),
        ("PUT", "/api/admin/ngrok/traffic-policy", {"yaml": "", "password": ADMIN}),
        ("POST", "/api/admin/reset", {"password": ADMIN}),
        ("DELETE", "/api/admin/incoming", {"password": ADMIN}),
        ("PUT", "/api/admin/accounts/password", {"username": "staff", "new_password": "another-password-1", "current_password": ADMIN}),
    )
    for method, path, body in requests:
        auth._sessions[session] = {**auth._sessions.get(session, {}), "username": "admin",
                                   "identity": auth.identity_of(auth.find_account("admin")),
                                   "created_at": auth.datetime.now(), "last_seen_at": auth.datetime.now()}
        body["code"] = fresh_totp("admin", admin.secret)
        assert admin.request(method, path, json=body, headers={"X-CSRF-Token": token}).status_code == 401, path
    assert changed == []
    assert auth.verify_credentials("staff", STAFF)


def test_sensitive_change_and_revocation_never_overlap(admin):
    """寫入期間持有帳號鎖：撤銷要等寫入完成，寫入開始後不會有已撤銷的登入混進來。"""
    token = admin.cookies["pb_session"]
    order = []

    permit = auth.SessionPermit(token)

    async def scenario():
        async with web.sensitive_change(permit):
            worker = threading.Thread(target=lambda: (mfa_accounts.reset_from_server("admin"), order.append("revoked")))
            worker.start()
            time.sleep(0.3)
            order.append("written")
        await asyncio.to_thread(worker.join)
        with pytest.raises(auth.SessionRevokedError):
            async with web.sensitive_change(permit):
                order.append("late write")

    asyncio.run(scenario())
    assert order == ["written", "revoked"]


def test_cancelled_request_does_not_keep_the_lock(admin):
    async def scenario():
        fd = await asyncio.to_thread(account_lock.acquire)

        async def change():
            async with web.sensitive_change(auth.SessionPermit(admin.cookies["pb_session"])):
                raise AssertionError("不應執行")

        task = asyncio.create_task(change())
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        account_lock.release(fd)
        await asyncio.sleep(0.2)
        with account_lock.hold(timeout=1):
            pass

    asyncio.run(scenario())


# ── 異常 ──

@pytest.mark.parametrize("content", [b"{", b"{}", b"[{}]"])
def test_unreadable_accounts_answer_503_and_never_use_old_data(staff, content):
    auth._ACCOUNTS_FILE.write_bytes(content)
    assert staff.get("/api/admin/accounts").status_code == 503
    assert staff.get("/admin").status_code == 503
    assert staff.get("/static/incoming/x.jpg").status_code == 503
    login = staff.get("/login")
    assert login.status_code == 200 and "loginForm" in login.text
    for path in ("/", "/app", "/pickup"):  # 帶著管理員 Cookie 的瀏覽器開客人頁面也正常
        assert staff.get(path).status_code == 200
    auth._ACCOUNTS_FILE.unlink()
    assert staff.get("/api/admin/accounts").status_code == 503


def test_unsafe_folder_stops_every_sign_in_but_not_guests(accounts, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "missing")
    client = _client()
    for username, password in (("staff", STAFF), ("admin", ADMIN)):
        response = post(client, "/api/auth/login", username=username, password=password)
        assert response.status_code == 503 and "mfa-check" in response.json()["detail"]
        assert str(tmp_path) not in response.text
    assert client.get("/app").status_code == 200 and client.get("/pickup").status_code == 200


def test_broken_key_does_not_skip_the_second_step(staff):
    (private_dir.path() / config.MFA_KEY_FILE_NAME).write_bytes(b"broken")
    client = _password("staff", STAFF)
    assert client.login["mfa"] == "code" and not _signed_in(client)
    refused = post(client, "/api/auth/mfa/verify", code=fresh_totp("staff", staff.secret))
    assert refused.status_code == 503 and refused.json()["reason"] == "totp_unavailable"
    assert post(client, "/api/auth/mfa/verify", recovery_code=staff.codes[0]).status_code == 200
    assert client.get(MFA).json()["key_unavailable"]


# ── 不外洩 ──

def test_responses_are_not_stored_and_need_csrf(admin):
    client = _client()
    for route in main.app.router.routes:
        path = getattr(route, "path", "")
        if "/mfa" not in path or "GET" in route.methods:
            continue
        for caller in (client, admin):
            response = caller.post(path, json={"code": "1", "password": "x", "username": "staff"})
            assert response.status_code == 403 and "CSRF" in response.json()["detail"], path
            assert response.headers["cache-control"] == "no-store", path
    assert admin.get(MFA).headers["cache-control"] == "no-store"
    assert client.get("/api/auth/mfa/stage").headers["cache-control"] == "no-store"
    waiting = _password()
    assert "no-store" in post(waiting, "/api/auth/mfa/verify", code="000000").headers["cache-control"]


def test_ticket_cookie_is_hidden_from_scripts(accounts):
    client = _client()
    header = post(client, "/api/auth/login", username="admin", password=ADMIN).headers["set-cookie"]
    assert "pb_mfa=" in header and "HttpOnly" in header and "SameSite=strict" in header


def test_logs_never_contain_secrets(accounts, caplog):
    caplog.set_level("DEBUG")
    client = _password()
    code = mfa_accounts.create_setup_code()
    post(client, "/api/auth/mfa/setup-code", code=code)
    setup = post(client, "/api/auth/mfa/setup").json()
    codes = post(client, "/api/auth/mfa/setup/confirm", code=totp(setup["secret"])).json()["recovery_codes"]
    client = _password()
    post(client, "/api/auth/mfa/verify", recovery_code=codes[0])
    text = caplog.text + json.dumps(auth._load_accounts())
    for value in (code, code.replace("-", ""), setup["secret"], *codes, *(c.replace("-", "") for c in codes)):
        assert value not in text


def test_log_redaction_covers_mfa_values():
    text = app_state.log_redactor.redact("pb_mfa=abcdef recovery_code: AAAAA-BBBBB setup_code=CCCC-DDDD otpauth://totp/x?secret=EEEE")
    assert not any(value in text for value in ("abcdef", "AAAAA", "CCCC", "EEEE"))


# ── CPU ──

def test_recovery_checks_queue_up_and_refuse_when_full():
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(5)

    async def scenario():
        jobs = [asyncio.create_task(hash_queue.run(slow)) for _ in range(1 + config.MFA_CODE_HASH_MAX_WAITING)]
        await asyncio.to_thread(started.wait, 5)
        with pytest.raises(hash_queue.BusyError):
            await hash_queue.run(slow)
        begin = time.monotonic()
        await asyncio.sleep(0)
        assert time.monotonic() - begin < 0.5  # 事件迴圈沒有被佔住
        release.set()
        await asyncio.gather(*jobs)
        await hash_queue.run(lambda: None)  # 名額都有歸還

    asyncio.run(scenario())


def test_bad_format_and_paused_attempts_never_reach_the_hash(staff, monkeypatch):
    hashed = []
    monkeypatch.setattr(mfa_codes, "matching_index", lambda *a: hashed.append(1))
    client = _password("staff", STAFF)
    for _ in range(config.MFA_ATTEMPT_LIMIT):
        assert post(client, "/api/auth/mfa/verify", recovery_code="bad").status_code == 403
    assert post(client, "/api/auth/mfa/verify", recovery_code=staff.codes[0]).status_code == 429
    assert hashed == []
