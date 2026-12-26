"""競爭條件：請求停在背景計算或檔案鎖時，登入或短效憑證被撤銷。每個測試都明確指定誰先執行。"""
import ast
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from app import (
    account_lock, app_state, auth, config, connection_settings, line_bot, main, mfa_accounts, mfa_codes, mfa_tickets,
    site_settings, thumbnails, web,
)
from mfa_helpers import BACKEND, enable, fresh_totp, grant, post, totp
from race_helpers import WAIT, Gate, interrupt
from test_mfa_login import (  # noqa: F401 — fixture 由 pytest 依名稱取用
    ADMIN, MFA, STAFF, _client, _password, _sign_in, _signed_in, accounts, admin, staff,
)

VERIFY = "/api/auth/mfa/verify"


def _same_browser(client):
    """同一個瀏覽器的另一個分頁：Cookie 相同。"""
    other = _client()
    for cookie in client.cookies.jar:
        other.cookies.set(cookie.name, cookie.value)
    return other


def _saved():
    return auth._ACCOUNTS_FILE.read_bytes()


def _codes_left(username):
    return mfa_accounts.recovery_codes_left(username)


# ── P1-01：登入途中的短效憑證 ──

def _expire(client, monkeypatch):
    later = mfa_tickets.time.monotonic() + config.MFA_SETUP_SECONDS + 1
    monkeypatch.setattr(mfa_tickets, "time", SimpleNamespace(monotonic=lambda: later))


def _cancel(client, monkeypatch):
    assert post(_same_browser(client), "/api/auth/mfa/cancel").status_code == 200


def _log_in_again(client, monkeypatch):
    name, password = client.account
    assert post(_same_browser(client), "/api/auth/login", username=name, password=password).status_code == 200


def _waiting(username, password):
    client = _password(username, password)
    client.account = username, password
    return client


REVOKE_TICKET = pytest.mark.parametrize("revoke", [_expire, _cancel, _log_in_again], ids=["expired", "cancelled", "replaced"])


@REVOKE_TICKET
def test_recovery_login_stops_when_the_ticket_dies_while_hashing(staff, monkeypatch, revoke):
    client = _waiting("staff", STAFF)
    sessions = set(auth._sessions)
    gate = Gate(monkeypatch, mfa_codes, "matching_index")
    refused = interrupt(gate, lambda: post(client, VERIFY, recovery_code=staff.codes[0]), lambda: revoke(client, monkeypatch))
    assert refused.status_code == 401 and refused.json()["reason"] == "expired"
    assert set(auth._sessions) == sessions and "pb_session" not in client.cookies
    assert _codes_left("staff") == 10  # 登入沒有完成，復原碼也沒有用掉


@REVOKE_TICKET
def test_code_login_stops_when_the_ticket_dies_while_waiting_for_the_file_lock(staff, monkeypatch, revoke):
    client = _waiting("staff", STAFF)
    code = fresh_totp("staff", staff.secret)
    sessions, before = set(auth._sessions), _saved()
    gate = Gate(monkeypatch, account_lock, "acquire")
    refused = interrupt(gate, lambda: post(client, VERIFY, code=code), lambda: revoke(client, monkeypatch))
    assert refused.status_code == 401 and refused.json()["reason"] == "expired"
    assert set(auth._sessions) == sessions and _saved() == before


def _setting_up():
    client = _waiting("admin", ADMIN)
    assert post(client, "/api/auth/mfa/setup-code", code=mfa_accounts.create_setup_code()).status_code == 200
    client.setup = post(client, "/api/auth/mfa/setup").json()["secret"]
    return client


def _new_setup_code(client, monkeypatch):
    mfa_accounts.create_setup_code()


@pytest.mark.parametrize("name", ["new_recovery_codes", "acquire"], ids=["hashing", "file-lock"])
@pytest.mark.parametrize("revoke", [_expire, _cancel, _log_in_again, _new_setup_code],
                         ids=["expired", "cancelled", "replaced", "new-setup-code"])
def test_first_setup_stops_when_the_ticket_dies(accounts, monkeypatch, revoke, name):
    client = _setting_up()
    gate = Gate(monkeypatch, mfa_codes if name == "new_recovery_codes" else account_lock, name)
    refused = interrupt(
        gate, lambda: post(client, "/api/auth/mfa/setup/confirm", code=totp(client.setup)), lambda: revoke(client, monkeypatch))
    assert refused.status_code == 401 and refused.json()["reason"] == "expired"
    assert not mfa_accounts.is_enabled("admin") and not auth._sessions and "pb_session" not in client.cookies


@REVOKE_TICKET
def test_setup_code_is_not_used_when_the_ticket_dies(accounts, monkeypatch, revoke):
    code = mfa_accounts.create_setup_code()
    client = _waiting("admin", ADMIN)
    gate = Gate(monkeypatch, mfa_codes, "matches")
    refused = interrupt(gate, lambda: post(client, "/api/auth/mfa/setup-code", code=code), lambda: revoke(client, monkeypatch))
    assert refused.status_code == 401
    assert post(client, "/api/auth/mfa/setup").status_code == 401
    # 授權碼沒有白白用掉，重新登入後仍可使用
    assert post(_password(), "/api/auth/mfa/setup-code", code=code).status_code == 200


def test_setup_from_an_older_setup_code_dies_with_it(accounts):
    """主機上重新產生授權碼之後，用舊授權碼取得的設定畫面不能完成設定，之後也不會恢復。"""
    old = _setting_up()
    code = mfa_accounts.create_setup_code()
    assert post(old, "/api/auth/mfa/setup/confirm", code=totp(old.setup)).status_code == 401
    new = _password(ip="198.51.100.8")
    assert post(new, "/api/auth/mfa/setup-code", code=code).status_code == 200  # 新授權碼已用掉，檔案不在了
    assert post(old, "/api/auth/mfa/setup/confirm", code=totp(old.setup)).status_code == 401
    secret = post(new, "/api/auth/mfa/setup").json()["secret"]
    assert post(new, "/api/auth/mfa/setup/confirm", code=totp(secret)).status_code == 200


def test_the_same_ticket_submitted_twice_signs_in_once(staff, monkeypatch):
    """同一張憑證同時送出驗證碼與復原碼（兩者都正確）：只有一個成功，另一個什麼都沒有用掉。"""
    client = _waiting("staff", STAFF)
    code = fresh_totp("staff", staff.secret)
    sessions = set(auth._sessions)
    real, barrier = account_lock.acquire, threading.Barrier(2)

    def together(*args):
        barrier.wait(WAIT)  # 兩個請求都通過前面的檢查，才一起搶鎖
        return real(*args)

    monkeypatch.setattr(account_lock, "acquire", together)
    tabs = _same_browser(client), _same_browser(client)
    with ThreadPoolExecutor(2) as pool:
        results = [job.result(WAIT) for job in (
            pool.submit(post, tabs[0], VERIFY, code=code), pool.submit(post, tabs[1], VERIFY, recovery_code=staff.codes[0]),
        )]
    assert sorted(response.status_code for response in results) == [200, 401]
    assert len(set(auth._sessions) - sessions) == 1
    used_code = auth.find_account("staff")["mfa"]["last_step"] != 0
    assert used_code is (results[0].status_code == 200)
    assert _codes_left("staff") == (9 if results[1].status_code == 200 else 10)


def test_replaced_enrollment_cannot_finish(staff, monkeypatch):
    """設定途中在另一個分頁重新開始：舊的 QR Code 不能完成更換。"""
    first = post(staff, f"{MFA}/enroll", password=STAFF, recovery_code=staff.codes[0]).json()["secret"]
    second = {}

    def start_again():
        second.update(post(_same_browser(staff), f"{MFA}/enroll", password=STAFF, code=fresh_totp("staff", staff.secret)).json())

    gate = Gate(monkeypatch, mfa_codes, "new_recovery_codes")
    refused = interrupt(gate, lambda: post(staff, f"{MFA}/enroll/confirm", code=totp(first)), start_again)
    assert refused.status_code == 409 and refused.json()["reason"] == "setup_expired"
    assert _signed_in(staff) and _codes_left("staff") == 9
    assert post(staff, f"{MFA}/enroll/confirm", code=totp(second["secret"])).status_code == 200


# ── P1-02：登入狀態 ──

def _log_out(client):
    other = _same_browser(client)
    return lambda: other.post("/api/auth/logout", headers={"X-CSRF-Token": other.get("/api/auth/csrf").json()["token"]})


def _enrolled(client):
    return totp(post(client, f"{MFA}/enroll", password=client.password, recovery_code=client.codes[0]).json()["secret"])


# 名稱 → (請求, 提交前最後一次取得帳號鎖是第幾次)。用掉驗證碼或復原碼時會先取得一次鎖
ACCOUNT_CHANGES = {
    "enroll-start": (lambda c: mfa_tickets.forget_session(c.cookies["pb_session"]) or post(c, f"{MFA}/enroll", password=c.password, recovery_code=c.codes[1]), 1),
    "enroll-confirm": (lambda c: post(c, f"{MFA}/enroll/confirm", code=c.enrolled), 1),
    "recovery-codes": (lambda c: post(c, f"{MFA}/recovery-codes", password=c.password, recovery_code=c.codes[1]), 2),
    "disable": (lambda c: post(c, f"{MFA}/disable", password=c.password, recovery_code=c.codes[1]), 2),
    "reset": (lambda c: post(c, f"{MFA}/reset", username="other", password=c.password, recovery_code=c.codes[1]), 2),
    "add-account": (lambda c: post(c, "/api/admin/accounts", username="new", password="new-password-1"), 1),
    "delete-account": (lambda c: _send(c, "DELETE", "/api/admin/accounts?username=other"), 1),
    "own-password": (lambda c: _send(c, "PUT", "/api/admin/accounts/password", username=c.name,
                                     new_password="changed-password-1", current_password=c.password, code=c.code), 2),
    "other-password": (lambda c: _send(c, "PUT", "/api/admin/accounts/password", username="other",
                                       new_password="changed-password-1", current_password=c.password, code=c.code), 2),
}
STAFF_CHANGES = {"disable"}  # admin 不能關閉自己的 MFA


def _send(client, method, path, **body):
    token = client.get("/api/auth/csrf").json()["token"]
    return client.request(method, path, json=body or None, headers={"X-CSRF-Token": token})


@pytest.fixture
def operator(request, accounts):
    name = "staff" if request.node.callspec.params.get("change") in STAFF_CHANGES else "admin"
    client = request.getfixturevalue(name)
    client.name, client.password = name, STAFF if name == "staff" else ADMIN
    auth.add_account("other", "other-password-1")
    enable("other")
    client.enrolled = _enrolled(client)
    return _verified(client)


def _verified(client):
    """範圍類的操作已經再次驗證；每次驗證的操作準備好一組還沒用過的驗證碼。"""
    client.code = fresh_totp(getattr(client, "name", "admin"), client.secret)
    grant(client.cookies["pb_session"])
    return client


@pytest.mark.parametrize("change", list(ACCOUNT_CHANGES))
def test_account_change_waiting_for_the_lock_stops_after_logout(operator, monkeypatch, change):
    request, nth = ACCOUNT_CHANGES[change]
    other_device = _sign_in(operator.name, operator.password, operator.secret)
    operator.code = fresh_totp(operator.name, operator.secret)
    first_step = []
    if nth == 2:  # 前面用掉驗證碼或復原碼是當時有效的登入做的，不算在內
        def recorded(real):
            def use(*args, **kwargs):
                result = real(*args, **kwargs)
                first_step.append(_saved())
                return result
            return use

        for name in ("use_recovery_code", "verify_totp"):
            monkeypatch.setattr(mfa_accounts, name, recorded(getattr(mfa_accounts, name)))
    before = _saved()
    sessions = set(auth._sessions)
    gate = Gate(monkeypatch, account_lock, "acquire", nth)
    refused = interrupt(gate, lambda: request(operator), _log_out(operator))
    assert refused.status_code == 401, refused.text
    assert _saved() == (first_step[0] if first_step else before)
    assert set(auth._sessions) < sessions  # 只少了登出的那一個，沒有新的
    assert "recovery_codes" not in refused.text and "secret" not in refused.text
    assert _signed_in(other_device) and not _signed_in(operator)


@pytest.mark.parametrize("change", ["enroll-confirm", "recovery-codes"])
def test_account_change_stops_when_logout_happens_while_hashing(operator, monkeypatch, change):
    before_change = ACCOUNT_CHANGES[change][0]
    mfa_before = auth.find_account("admin")["mfa"]["secret"], auth.find_account("admin")["auth_version"]
    gate = Gate(monkeypatch, mfa_codes, "new_recovery_codes")
    refused = interrupt(gate, lambda: before_change(operator), _log_out(operator))
    assert refused.status_code == 401
    account = auth.find_account("admin")
    assert (account["mfa"]["secret"], account["auth_version"]) == mfa_before
    assert not auth._sessions


@pytest.mark.parametrize("change", ["add-account", "delete-account", "other-password", "own-password"])
@pytest.mark.parametrize("revoke", [
    lambda: mfa_accounts.reset_from_server("admin"),
    lambda: auth.change_password("admin", "elsewhere-password-1"),
], ids=["server-reset", "password-changed"])
def test_account_change_stops_when_the_account_is_revoked(operator, monkeypatch, change, revoke):
    after = []
    request, nth = ACCOUNT_CHANGES[change]
    gate = Gate(monkeypatch, account_lock, "acquire", nth)

    def meanwhile():
        revoke()
        after.append(_saved())

    assert interrupt(gate, lambda: request(operator), meanwhile).status_code == 401
    assert _saved() == after[0]


SENSITIVE_ROUTES = {
    "system-settings": ("PUT", "/api/admin/system-settings", {"values": {"admin_allowed_networks": []}, "password": ADMIN}),
    "backup": ("POST", "/api/admin/backup", {"password": ADMIN, "include_sensitive": True}),
    "restore": ("POST", "/api/admin/restore/one/confirm", {"password": ADMIN}),
    "delete-previous": ("POST", "/api/admin/restore/previous/old/delete", {"password": ADMIN}),
    "reset": ("POST", "/api/admin/reset", {"password": ADMIN}),
    "clear-photos": ("DELETE", "/api/admin/incoming", {"password": ADMIN}),
    "delete-photos": ("POST", "/api/admin/incoming/delete", {"filenames": ["a.jpg"], "password": ADMIN}),
    "open-gallery": ("POST", "/api/admin/gallery-settings", {"enabled": True, "watermark_text": "", "password": ADMIN}),
    "line-save": ("POST", "/api/admin/line/config", {"channel_secret": "s", "channel_access_token": "t"}),
    "line-clear": ("DELETE", "/api/admin/line/config", None),
    "ngrok-domain": ("POST", "/api/admin/ngrok/domain", {"domain": "photo.example.com"}),
    "ngrok-token": ("POST", "/api/admin/ngrok/token", {"auth_token": "t"}),
    "ngrok-clear": ("DELETE", "/api/admin/ngrok/config", None),
    "ngrok-policy": ("PUT", "/api/admin/ngrok/traffic-policy", {"yaml": "", "password": ADMIN}),
    "cloudflare-save": ("POST", "/api/admin/cloudflare/config", {"mode": "quick"}),
    "cloudflare-clear": ("DELETE", "/api/admin/cloudflare/config", None),
}


@pytest.fixture
def writes(monkeypatch):
    """記下真正的寫入，不執行；路由與登入檢查都是正式的程式。"""
    done = []

    def spy(owner, name, result=None):
        monkeypatch.setattr(owner, name, lambda *args, **kwargs: done.append(name) or result)

    from app import backup, ngrok_policy, photo_library
    from app.routes import reset
    spy(app_state.runtime_settings, "update", {})
    spy(app_state.backup_jobs, "prepare")
    monkeypatch.setattr(app_state.restore_jobs, "pending_for", lambda name: SimpleNamespace(id="one", info=None))
    spy(app_state.restore_jobs, "claim")
    spy(backup, "delete_pre_restore_dir")
    spy(reset, "_run_reset")
    spy(photo_library, "delete_photos", ([], []))
    spy(ngrok_policy, "save_policy_text")
    monkeypatch.setattr(site_settings, "load_gallery_config", lambda: {"enabled": False, "watermark_text": "x"})
    spy(site_settings, "save_gallery_config")
    monkeypatch.setattr(thumbnails, "invalidate_public_thumbs", lambda: None)
    monkeypatch.setattr(line_bot, "check_access_token", lambda token: {"state": "ok", "detail": ""})
    for name in ("save_line_config", "clear_line_config", "save_ngrok_domain", "save_ngrok_token", "clear_ngrok_config",
                 "write_cloudflare_config", "clear_cloudflare_config"):
        spy(connection_settings, name)
    return done


@pytest.mark.parametrize("route", list(SENSITIVE_ROUTES))
def test_sensitive_route_waiting_for_the_lock_stops_after_logout(admin, writes, monkeypatch, route):
    method, path, body = SENSITIVE_ROUTES[route]
    body, nth = dict(body or {}), 1
    _verified(admin)
    if "password" in body:  # 每次驗證：第一次取得鎖是用掉驗證碼，第二次才是寫入
        body["code"], nth = admin.code, 2
    gate = Gate(monkeypatch, account_lock, "acquire", nth)
    refused = interrupt(gate, lambda: _send(admin, method, path, **body), _log_out(admin))
    assert refused.status_code == 401, refused.text
    assert writes == []


# ── 提交與撤銷的先後 ──

def test_logout_during_a_write_waits_without_blocking_the_service(admin, monkeypatch):
    """寫入已經開始：登出等它完成才回覆；等待期間同一個事件迴圈仍能服務客人。登出後新登入也不存在。"""
    enrolled = _enrolled(_with_login(admin, "admin", ADMIN))
    gate = Gate(monkeypatch, auth, "_save_accounts")
    order = []

    async def scenario():
        transport = httpx.ASGITransport(app=main.app, client=("198.51.100.7", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", cookies=dict(admin.cookies)) as http:
            headers = {"X-CSRF-Token": (await http.get("/api/auth/csrf")).json()["token"]}

            async def send(name, path, **options):
                response = await http.post(path, headers=headers, **options)
                order.append(name)
                return response

            confirm = asyncio.create_task(send("confirm", f"{MFA}/enroll/confirm", json={"code": enrolled}))
            await asyncio.to_thread(gate.wait)
            logout = asyncio.create_task(send("logout", "/api/auth/logout"))
            for _ in range(3):  # 事件迴圈沒有被佔住
                assert (await asyncio.wait_for(http.get("/pickup"), WAIT)).status_code == 200
            assert order == []
            gate.open()
            return await asyncio.wait_for(asyncio.gather(confirm, logout), WAIT)

    confirm, logout = asyncio.run(scenario())
    assert (confirm.status_code, logout.status_code) == (200, 200)  # 寫入在先，所以更換有效
    assert not auth._sessions  # 但登出的瀏覽器不會因為換了新的登入而又變成已登入
    late = _client()
    late.cookies.set("pb_session", confirm.cookies["pb_session"])
    assert not _signed_in(late)


def _with_login(client, name, password):
    client.name, client.password = name, password
    return client


@pytest.mark.parametrize("step", ["verify", "setup"])
def test_cancel_before_the_answer_arrives_also_ends_the_new_session(accounts, monkeypatch, step):
    """伺服器剛完成登入、瀏覽器還沒收到 Cookie 時按取消：之後收到的 Cookie 無效。"""
    if step == "setup":
        client = _setting_up()
        path, code = "/api/auth/mfa/setup/confirm", totp(client.setup)
    else:
        secret, _ = enable("staff")
        client = _password("staff", STAFF)
        path, code = VERIFY, fresh_totp("staff", secret)
    gate = Gate(monkeypatch, web, "set_session_cookie")
    done = interrupt(gate, lambda: post(client, path, code=code), lambda: _cancel(client, monkeypatch))
    assert done.status_code == 200 and not _signed_in(client) and not auth._sessions


@pytest.mark.parametrize("stop", [_cancel, _log_in_again])
def test_cancel_before_the_answer_arrives_also_ends_the_new_setup(accounts, monkeypatch, stop):
    """授權碼已經用掉、瀏覽器還沒收到新的 Cookie 時取消：之後收到的 Cookie 不能繼續首次設定。"""
    client = _waiting("admin", ADMIN)
    code = mfa_accounts.create_setup_code()
    gate = Gate(monkeypatch, web, "set_login_ticket")
    done = interrupt(gate, lambda: post(client, "/api/auth/mfa/setup-code", code=code), lambda: stop(client, monkeypatch))
    assert done.status_code == 200
    late = _client()
    late.cookies.set(config.MFA_COOKIE_NAME, done.cookies[config.MFA_COOKIE_NAME])
    assert post(late, "/api/auth/mfa/setup").status_code == 401


def test_the_old_login_cannot_end_the_new_one_once_it_is_in_use(admin):
    code = _enrolled(_with_login(admin, "admin", ADMIN))
    old = _same_browser(admin)
    assert post(admin, f"{MFA}/enroll/confirm", code=code).status_code == 200 and _signed_in(admin)
    assert _log_out(old)().status_code == 200
    assert _signed_in(admin)


def test_a_failed_write_keeps_the_ticket_and_creates_nothing(staff, monkeypatch):
    client = _password("staff", STAFF)
    code = fresh_totp("staff", staff.secret)
    sessions, before = set(auth._sessions), _saved()

    def full(*args):
        raise OSError("磁碟已滿")

    with monkeypatch.context() as broken:
        broken.setattr(auth, "atomic_write_json", full)
        assert post(client, VERIFY, code=code).status_code == 500
    assert set(auth._sessions) == sessions and _saved() == before
    assert post(client, VERIFY, code=code).status_code == 200


def test_changes_logouts_and_cancels_together_never_deadlock(staff):
    """每一輪都讓改帳號、敏感變更、登出、取消與開始設定同時搶兩個鎖；任何死鎖都會逾時。"""
    def sensitive(session):
        async def change():
            async with web.sensitive_change(auth.SessionPermit(session)):
                pass
        asyncio.run(change())

    for _ in range(5):
        sessions = [auth.create_session("staff") for _ in range(3)]
        ticket = mfa_tickets.start_login(mfa_tickets.VERIFY, auth.identity_of(auth.find_account("staff")))
        jobs = [
            lambda: mfa_accounts.regenerate_recovery_codes(auth.SessionPermit(sessions[0]).identity, auth.SessionPermit(sessions[0])),
            lambda: sensitive(sessions[1]),
            lambda: mfa_tickets.start_enrollment(auth.SessionPermit(sessions[2])),
            lambda: [mfa_tickets.end_session(session) for session in sessions],
            lambda: mfa_tickets.cancel_login(ticket),
        ]
        barrier = threading.Barrier(len(jobs))

        def run(job):
            barrier.wait(WAIT)
            try:
                job()
            except auth.SessionRevokedError:
                pass  # 登出先發生

        with ThreadPoolExecutor(len(jobs)) as pool:
            for running in [pool.submit(run, job) for job in jobs]:
                running.result(WAIT)
        assert not any(session in auth._sessions for session in sessions)


def test_sensitive_blocks_never_wait():
    """web.sensitive_change() 裡面使用 await 會讓事件迴圈在持有鎖時切換到別的請求。"""
    found = 0
    for path in (BACKEND / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.AsyncWith) and "sensitive_change" in ast.unparse(node.items[0]):
                found += 1
                waits = [child for part in node.body for child in ast.walk(part)
                         if isinstance(child, (ast.Await, ast.AsyncWith, ast.AsyncFor))]
                assert not waits, f"{path.name}:{node.lineno}"
    assert found >= 14


NEEDS_PERMIT = {
    "auth": {"add_account", "delete_account", "change_password"},
    "mfa_accounts": {"verify_totp", "use_recovery_code", "regenerate_recovery_codes", "enable", "disable", "reset",
                     "use_setup_code"},
    "tunnels": {"start"},
}
SERVER_ONLY = {"create_setup_code", "reset_from_server"}  # 沒有授權檢查：能在主機上以服務帳號執行指令的人才可使用


def test_web_changes_always_carry_a_permit_and_server_commands_stay_on_the_server():
    """漏帶 permit 的呼叫照樣能執行，只是登出後仍會寫入，一般測試看不出來。"""
    checked = 0
    for path in (BACKEND / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        if path.name not in ("settings_cli.py", "mfa_accounts.py"):
            assert not names & SERVER_ONLY, path.name
        if path.name not in ("auth.py", "mfa_accounts.py"):
            assert "edit_accounts" not in names, path.name
        if path.name in ("auth.py", "mfa_accounts.py", "settings_cli.py"):
            continue
        allowed = set()
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
            parts = [call.func, *call.args]
            if any("permit" in ast.unparse(part).lower() for part in (*call.args, *(k.value for k in call.keywords))):
                allowed.update(id(part) for part in parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in NEEDS_PERMIT.get(ast.unparse(node.value), ()):
                assert id(node) in allowed, f"{path.name}:{node.lineno}"
                checked += 1
    assert checked >= 10
