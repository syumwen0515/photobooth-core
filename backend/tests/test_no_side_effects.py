"""高風險操作被拒絕時，真正的檔案與狀態都沒有改變，不只看回應的狀態碼。

照片、設定、帳號、備份與還原前資料都是真的，放在暫存的 storage；只有會連網或啟動外部程式的那一步換成紀錄
（ngrok、cloudflared、LINE 測試、下載執行檔、開始還原）。每個操作都有對照：正確授權時，同一份快照一定會改變，
所以快照看得到這個操作的作用。
"""
import hashlib
import os
import time
from pathlib import Path

import pytest

from app import (
    app_state, auth, backup, cloudflared_manager, config, connection_settings, event_mode, file_times, line_bot, mfa_tickets,
    ngrok_manager, photo_deletion, photo_stats, pickup_access, pickup_clock, pickup_codes,
    pickup_sessions, restore_flow, site_settings, step_up, template_store, tunnels,
)
from app.backup_jobs import BackupJobManager
from app.restore_jobs import STATE_VERIFIED, PendingRestore, RestoreManager
from app.runtime_settings import RuntimeSettings
from mfa_helpers import enable, fresh_totp, grant
from test_mfa_login import ADMIN, STAFF, _client, accounts, admin, staff  # noqa: F401
from test_mfa_races import _log_out
from test_step_up import (
    ACCOUNTS, CONNECTIONS, EVERY_TIME, LEFTOVER_STATE, MFA_CHANGES, PHOTO_REVISION, RUNNABLE, SCOPED, SCOPED_CASES, _proof, _run,
)

STAFF_ALLOWED = {("POST", "/api/admin/incoming/delete"), ("POST", "/api/admin/step-up")} | {
    key for key in MFA_CHANGES if key[1] != "/api/admin/mfa/reset"}  # 子帳號本來就能對自己做
# 成功時不改變檔案：交出金鑰或授權，另外比對回應與授權紀錄
CASES = [(None, key) for key in RUNNABLE] + SCOPED_CASES


SESSION_ROUTES = {f"{config.API_ADMIN_PICKUP_ROUTE}/{name}" for name in ("sessions", "sessions/change", "sessions/revoke", "move", "limit", "clock")}


def _tree(folder: Path) -> dict:
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
            for path in sorted(folder.rglob("*"))} if folder.exists() else {}


@pytest.fixture
def house(admin, tmp_path, monkeypatch, request):  # noqa: F811
    storage, old_root = tmp_path / "house" / "storage", config.STORAGE_DIR
    storage.mkdir(parents=True)
    for name, value in vars(config).copy().items():
        if name.isupper() and isinstance(value, Path) and value.is_relative_to(old_root):
            monkeypatch.setattr(config, name, storage / value.relative_to(old_root))
    restore_flow._ensure_storage_dirs()
    for module, name, value in (
        (pickup_codes, "code_by_file", {}), (pickup_codes, "code_to_file", {}), (photo_deletion, "_recent", {}),
        (site_settings, "gallery_hidden_cache", None), (site_settings, "gallery_config_cache", None),
    ):
        monkeypatch.setattr(module, name, value)
    template_store.clear_cache()
    names = ["a.jpg", "b.jpg", "c.jpg"]
    for name in names:
        (config.INCOMING_DIR / name).write_bytes(name.encode())
    pickup_codes.assign_codes(names)
    site_settings.save_gallery_config({"enabled": False, "watermark_text": "before"})
    for name in ("NGROK_AUTHTOKEN", "NGROK_AUTH_TOKEN", "NGROK_DOMAIN", "CLOUDFLARE_TUNNEL_TOKEN", "CLOUDFLARE_TUNNEL_HOSTNAME",
                 "LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    connection_settings.save_ngrok_token("stored-ngrok-token")
    connection_settings.write_cloudflare_config({"mode": "quick", "hostname": "old.example.com"})
    connection_settings.save_line_config("stored-secret", "stored-access-token")
    config.NGROK_TRAFFIC_POLICY_FILE.write_text("on_http_request: []\n", encoding="utf-8")
    monkeypatch.setattr(app_state, "runtime_settings", RuntimeSettings(config.SYSTEM_SETTING_SPECS, config.SYSTEM_SETTINGS_FILE))
    app_state.runtime_settings.update({"login_rate_limit": 15, "csrf_trusted_origins": ["https://kept.example.com"]})
    previous = storage.with_name(backup.pre_restore_prefix(storage) + "20260101-000000")
    previous.mkdir()
    (previous / "old.jpg").write_bytes(b"old")

    jobs = BackupJobManager(tmp_path / "work", storage, ttl_seconds=600, free_space_margin=0, filename_prefix="b", extension=".pbbak")
    monkeypatch.setattr(app_state, "backup_jobs", jobs)
    job = jobs.prepare("admin", True)
    jobs.run(job)
    assert job.state == "ready"
    restores = RestoreManager(tmp_path / "work", ttl_seconds=600)
    upload = tmp_path / "work" / "upload.pbbak"
    upload.write_bytes(b"verified")
    restores._pending = PendingRestore(
        id="one", owner="admin", path=upload, filename="b.pbbak", state=STATE_VERIFIED, deadline=float("inf"), key=b"k" * 32)
    monkeypatch.setattr(app_state, "restore_jobs", restores)
    auth.add_account("other", "other-password-1")
    enable("other")

    launched = []

    def external(owner, name, result):
        monkeypatch.setattr(owner, name, lambda *args, **kwargs: launched.append(name) or result)

    async def restore(*_args):
        launched.append("run_restore")

    monkeypatch.setattr(restore_flow, "run_restore", restore)
    external(ngrok_manager, "start_tunnel", "https://x.example.com")
    external(ngrok_manager, "stop_tunnel", None)
    monkeypatch.setattr(ngrok_manager, "is_active", lambda: False)
    external(cloudflared_manager, "start", {"public_url": "https://y.example.com"})
    monkeypatch.setattr(cloudflared_manager, "is_running", lambda: False)
    monkeypatch.setattr(cloudflared_manager, "binary_version", lambda path: "1")
    monkeypatch.setattr(line_bot, "check_access_token", lambda token: {"state": "ok", "detail": ""})
    monkeypatch.setattr(cloudflared_manager, "install_binary",
                        lambda path, commit: commit(lambda: launched.append("install_binary")) or str(path))
    for name in ("_wanted", "_approval", "_launched", "_process"):
        monkeypatch.setattr(tunnels, name, None)
    monkeypatch.setattr(tunnels, "_leftovers", [])
    callspec = getattr(request.node, "callspec", None)
    if callspec and callspec.params.get("key", ("", ""))[1] == config.API_ADMIN_TUNNEL_EVENT_ROUTE:  # 要先有 admin 啟動過的通道
        monkeypatch.setattr(event_mode, "_machine_id", lambda: "this-machine")
        monkeypatch.setattr(tunnels, "_event", None)
        monkeypatch.setattr(tunnels, "_wanted", "ngrok")
        monkeypatch.setattr(tunnels, "_approval", tunnels._approve("ngrok", 8000))
        tunnels.save()
    if callspec and callspec.params.get("key", ("", ""))[1] in (  # 要先有認不出來的舊程序
        config.API_ADMIN_TUNNEL_EXCEPTION_ROUTE, config.API_ADMIN_TUNNEL_LEFTOVER_ROUTE
    ):
        monkeypatch.setattr(tunnels, "_leftovers", [{"provider": "ngrok", "owner": None, "pid": 1, "started": None}])
        monkeypatch.setattr(tunnels, "leftover_state", lambda: LEFTOVER_STATE if tunnels._leftovers else None)
        tunnels.save()

    route = callspec.params.get("key", ("", ""))[1] if callspec else ""
    if route == f"{config.API_ADMIN_PICKUP_ROUTE}/replacement":  # 要先有被換掉的照片
        (config.INCOMING_DIR / "a.jpg").write_bytes(b"changed")
        _, modified, changed = map(int, PHOTO_REVISION.split("-"))
        os.utime(config.INCOMING_DIR / "a.jpg", ns=(modified, modified))
        monkeypatch.setattr(file_times, "changed_at", lambda path, info: changed)  # 一般的寫入不能指定改變時間
        pickup_access.check_photos(lambda: False)
    elif route == f"{config.API_ADMIN_PICKUP_ROUTE}/upgrade":  # 要先是沒有授權紀錄的既有照片
        config.PICKUP_ACCESS_FILE.unlink()
        for record in (config.PICKUP_GUARD_FILE_NAME, config.PICKUP_LEDGER_FILE_NAME):
            (config.MFA_SECRETS_DIR / record).unlink(missing_ok=True)
        config.PHOTO_CODES_FILE.write_text('{"a.jpg": "ABC234"}', encoding="utf-8")
        pickup_codes.load_photo_codes()
    elif route in SESSION_ROUTES:
        now = int(time.time())
        pickup_sessions.create("舊活動", now + 60, 0, "1" * 32, pickup_access.intake_version(), pickup_sessions.NO_CHECK)
        data = pickup_access._data.copy()
        session_id = data.intake["session_id"]
        grants = [data.current("a.jpg")[1]]
        data.change_grant(grants[0], session_id=session_id)
        data.expire([session_id], grants)  # 已過期：延長、移動與單筆期限都是重新開放
        pickup_access._save_tighter(data, [], [])
        if route.endswith("/sessions"):  # 收件方式不明時，建立場次要再次驗證
            data = data.copy()
            data.intake = None
            pickup_access._save_tighter(data, [], [])
        if route.endswith("/clock"):
            monkeypatch.setattr(pickup_clock, "_base", pickup_clock._base._replace(doubt=pickup_clock.REBUILT))
            pickup_clock.save(pickup_clock.read())
    elif route.startswith(config.API_ADMIN_PICKUP_ROUTE):  # 要先有暫停中的照片與不明的收件政策
        (config.MFA_SECRETS_DIR / config.PICKUP_GUARD_FILE_NAME).unlink()
        pickup_codes.load_photo_codes()

    def snapshot():
        app_state.runtime_settings.load()
        return {
            "storage 與還原前資料": _tree(tmp_path / "house"), "備份工作資料夾": _tree(tmp_path / "work"),
            "帳號檔": auth._ACCOUNTS_FILE.read_bytes(), "受保護資料夾": _tree(config.MFA_SECRETS_DIR),
            "備份": [(item.id, item.state, item.downloads) for item in jobs._jobs.values()],
            "還原": restores._pending.state, "重置中": app_state.reset_active, "刪除中": photo_deletion.in_progress(),
            "公開相簿": dict(site_settings.load_gallery_config()), "取件碼": dict(pickup_codes.code_by_file),
            "系統參數": {spec["key"]: app_state.setting(spec["key"]) for spec in config.SYSTEM_SETTING_SPECS},
            "LINE": connection_settings.load_line_config(), "通道": (tunnels._wanted, tunnels._approval, list(tunnels._leftovers)),
            "啟動的外部程式": list(launched), "設定中的驗證器": len(mfa_tickets._enrollments),
            "免重複驗證": len(mfa_tickets._step_ups),
        }

    admin.snapshot, admin.job = snapshot, job
    yield admin
    (config.MFA_SECRETS_DIR / config.TUNNEL_STATE_FILE_NAME).unlink(missing_ok=True)
    pickup_codes.code_by_file.clear()
    template_store.clear_cache()
    photo_stats.clear_cache()
    site_settings.clear_cache()
    app_state.log_redactor.invalidate_secrets()
    connection_settings.reload_line_bot()


def _call(client, house, scope, key, **extra):
    table = dict(SCOPED[scope] if scope else EVERY_TIME)
    url, body = table[key]
    url = url.replace("backup/job", f"backup/{house.job.id}").replace(
        "previous/old", f"previous/{backup.list_pre_restore_dirs(config.STORAGE_DIR)[0]['name']}")
    if url == f"{config.API_ADMIN_PICKUP_ROUTE}/open":  # 畫面上看到的版本
        body = {**body, "token": pickup_access.photo_state("a.jpg")["pickup_token"]}
    if url == f"{config.API_ADMIN_PICKUP_ROUTE}/reissue":
        body = {**body, "version": pickup_access.photo_state("a.jpg")["pickup_version"], "terms": {"unlimited": True}}  # 紀錄遺失，期限不明
    if url == f"{config.API_ADMIN_PICKUP_ROUTE}/revoke-selected":
        body = {**body, "photos": [{"filename": "a.jpg", "version": pickup_access.photo_state("a.jpg")["pickup_version"]}]}
    if url == f"{config.API_ADMIN_PICKUP_ROUTE}/upgrade":
        body = {**body, "token": pickup_access.status()["upgrade"]["token"]}
    if url == f"{config.API_ADMIN_PICKUP_ROUTE}/intake":
        body = {**body, "version": pickup_access.intake_version()}
    if url in SESSION_ROUTES:
        shown, version = pickup_sessions.overview(), pickup_access.photo_state("a.jpg")["pickup_version"]
        session = {"session_id": shown["sessions"][0]["id"], "version": shown["sessions"][0]["version"]}
        body = {**body, **{"sessions": {"intake": shown["intake"]["version"], "ends_at": shown["now"] + 3600},
                           "change": {**session, "ends_at": shown["now"] + 3600}, "revoke": session,
                           "move": {"photos": [{"filename": "a.jpg", "version": version}]},
                           "limit": {"version": version, "until": shown["now"] + 3600}, "clock": {"offset": shown["clock"]["offset"]}}[url.rsplit("/", 1)[1]]}
    table[key] = (url, body)
    return _run(client, key, table, **extra)


def _unchanged(before, after):
    assert {name: after[name] for name in before if after[name] != before[name]} == {}


@pytest.mark.parametrize("scope, key", CASES)
def test_refused_request_changes_nothing_and_an_approved_one_does(house, staff, scope, key):  # noqa: F811
    proof = {} if scope else _proof(house, key)
    before = house.snapshot()

    def refused(client, expected, **extra):
        response = _call(client, house, scope, key, **extra)
        assert response.status_code in expected, response.text
        assert house.job.key.hex() not in response.text and b"PRIVATE" not in response.content
        _unchanged(before, house.snapshot())

    refused(_client(), (401,), **proof)
    if key not in STAFF_ALLOWED:
        code = fresh_totp("staff", staff.secret) if not scope else ""
        before = house.snapshot()  # 只有「上次使用的驗證碼」往前移
        field = "" if scope else next(name for name in proof if name != "code")  # 改密碼的欄位名稱不同
        refused(staff, (403,), **({field: STAFF, "code": code} if not scope else {}))
    if scope:
        refused(house, (403,))
        grant(house.cookies["pb_session"], CONNECTIONS if scope == ACCOUNTS else ACCOUNTS)
        before = house.snapshot()
        refused(house, (403,))
        grant(house.cookies["pb_session"], scope)
        before = house.snapshot()
    else:
        password = next(name for name in proof if name != "code")
        refused(house, (400, 403), **{password: ADMIN})  # 沒有驗證碼
        refused(house, (403,), **{password: ADMIN, "code": "000"})
        refused(house, (403,), **{password: "wrong", "code": proof["code"]})
        proof = _proof(house, key)
        before = house.snapshot()
    done = _call(house, house, scope, key, **proof)
    assert done.status_code == 200, done.text
    after = house.snapshot()
    # 每次驗證都會用掉驗證碼，所以帳號檔一定不同；另外至少要有一項是這個操作自己的作用
    changed = {name for name in before if after[name] != before[name]}
    if not (changed - {"帳號檔"}):
        assert key in (("PUT", "/api/admin/accounts/password"), ("POST", "/api/admin/mfa/reset"), ("POST", "/api/admin/mfa/recovery-codes"),
                       ("POST", "/api/admin/accounts"), ("DELETE", "/api/admin/accounts"),
                       ("POST", "/api/admin/backup/{job_id}/key")), (key, changed)


@pytest.mark.parametrize("key", RUNNABLE)
def test_login_that_ends_right_after_verification_changes_nothing(house, monkeypatch, key):  # noqa: F811
    """驗證通過、還沒提交時登入失效：提交時再確認一次，之後的檔案與狀態都沒有改變。"""
    real, before = step_up.Confirmation._passed, []

    def passed(self):
        permit = real(self)
        mfa_tickets.end_session(self.token)
        before.append(house.snapshot())
        return permit

    monkeypatch.setattr(step_up.Confirmation, "_passed", passed)
    refused = _call(house, house, None, key, **_proof(house, key))
    assert house.job.key.hex() not in refused.text
    _unchanged(before[0], house.snapshot())
    if key[1] in ("/api/admin/step-up", "/api/admin/backup/{job_id}/download"):
        # 這兩個只發給授權，而且在登入失效之前就完成；授權跟著登入一起消失，之後都不能用
        assert not mfa_tickets._step_ups
        assert house.get(f"/api/admin/backup/{house.job.id}/download").status_code == 401
    else:
        assert refused.status_code == 401


@pytest.mark.parametrize("provider, scope, key, extra", [
    ("ngrok", CONNECTIONS, ("POST", "/api/admin/ngrok/token"), {}),
    ("ngrok", CONNECTIONS, ("POST", "/api/admin/ngrok/domain"), {"domain": "new.example.com"}),
    ("cloudflare", CONNECTIONS, ("POST", "/api/admin/cloudflare/config"), {"hostname": "new.example.com"}),
    ("ngrok", None, ("PUT", "/api/admin/ngrok/traffic-policy"), {}),
    ("cloudflare", None, ("PUT", "/api/admin/system-settings"), {}),
])
def test_saving_a_setting_ends_the_tunnel_approval_at_once(house, monkeypatch, provider, scope, key, extra):  # noqa: F811
    monkeypatch.setattr(tunnels, "_port", 8000)
    monkeypatch.setattr(tunnels, "_wanted", provider)
    monkeypatch.setattr(tunnels, "_approval", tunnels._approve(provider, 8000))
    if scope:
        grant(house.cookies["pb_session"], scope)
    done = _call(house, house, scope, key, **extra, **({} if scope else _proof(house, key)))
    assert done.status_code == 200, done.text
    assert tunnels._wanted == provider and tunnels._approval is None


@pytest.mark.parametrize("scope, key", SCOPED_CASES)
def test_scoped_operation_after_logout_changes_nothing(house, scope, key):  # noqa: F811
    grant(house.cookies["pb_session"], scope)
    cookie = house.cookies["pb_session"]
    _log_out(house)()
    house.cookies.set("pb_session", cookie)  # 直接拿舊的登入再試
    before = house.snapshot()
    assert _call(house, house, scope, key).status_code in (401, 403)
    _unchanged(before, house.snapshot())
