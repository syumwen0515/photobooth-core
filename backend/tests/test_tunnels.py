"""外網通道的自動恢復、重試、狀態與重複操作（app/tunnels.py），以模擬的通道程序測試。"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import (
    app_state, auth, cloudflared_manager, config, connection_settings, event_mode, leftover_process, main, mfa_accounts,
    ngrok_manager, persistence, private_dir, restore_flow, tunnels, web,
)
from mfa_helpers import operator_session
from race_helpers import Gate, interrupt

NGROK_API = f"{config.API_ADMIN_PREFIX}/ngrok"
CF_API = f"{config.API_ADMIN_PREFIX}/cloudflare"
STATUS = config.API_ADMIN_TUNNEL_STATUS_ROUTE


def state_file():
    return config.MFA_SECRETS_DIR / config.TUNNEL_STATE_FILE_NAME


def write_state(content):
    private_dir.replace_file(config.TUNNEL_STATE_FILE_NAME, content.encode(), "測試")


class FakeTunnel:
    """代替 ngrok 與 cloudflared：記錄啟動次數，可以設定失敗或中斷。"""

    def __init__(self):
        self.running = {"ngrok": False, "cloudflare": False}
        self.connected = True
        self.starts = []
        self.fail = None
        self.url = "https://a.example.com"
        self.on_start = None

    def start(self, provider, port):
        self.starts.append((provider, port))
        if self.on_start:
            self.on_start()
        if self.fail:
            raise self.fail
        self.running[provider] = True
        return self.url

    def stop(self, provider):
        self.running[provider] = False


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=1000.0, wall=0.0)  # wall：系統時間和真正的時間相差幾秒
    # 只換掉這個模組的時鐘：再次驗證的期限也用單調時鐘，在剛開機的主機上會變成過期
    monkeypatch.setattr(tunnels, "time", SimpleNamespace(monotonic=lambda: now.value, time=lambda: time.time() + now.wall))
    return now


@pytest.fixture
def fake(tmp_path, monkeypatch):
    for name in ("NGROK_AUTHTOKEN", "NGROK_AUTH_TOKEN", "NGROK_DOMAIN", "CLOUDFLARE_TUNNEL_TOKEN",
                 "CLOUDFLARE_TUNNEL_HOSTNAME", "PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tunnels.sys, "argv", ["uvicorn"])
    for name in ("TUNNEL_STATE_LEGACY_FILE", "NGROK_CONFIG_FILE", "NGROK_TRAFFIC_POLICY_FILE", "CLOUDFLARE_CONFIG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / getattr(config, name).name)
    connection_settings.save_ngrok_token("ngrok-token-value")
    tunnel = FakeTunnel()
    monkeypatch.setattr(ngrok_manager, "is_active", lambda: tunnel.running["ngrok"])
    monkeypatch.setattr(ngrok_manager, "is_connected", lambda: tunnel.running["ngrok"] and tunnel.connected)
    monkeypatch.setattr(ngrok_manager, "get_tunnel_url", lambda: tunnel.url if tunnel.running["ngrok"] else None)
    monkeypatch.setattr(ngrok_manager, "start_tunnel", lambda port, *_a: tunnel.start("ngrok", port))
    monkeypatch.setattr(ngrok_manager, "update_traffic_policy", lambda _policy: None)
    monkeypatch.setattr(ngrok_manager, "stop_tunnel", lambda: tunnel.stop("ngrok"))
    monkeypatch.setattr(cloudflared_manager, "is_running", lambda: tunnel.running["cloudflare"])
    monkeypatch.setattr(cloudflared_manager, "is_active", lambda: tunnel.running["cloudflare"] and tunnel.connected)
    monkeypatch.setattr(cloudflared_manager, "get_tunnel_url", lambda: tunnel.url if tunnel.running["cloudflare"] else None)
    monkeypatch.setattr(cloudflared_manager, "refresh_connection", lambda: None)
    monkeypatch.setattr(cloudflared_manager, "start",
                        lambda port, *_a: {"public_url": tunnel.start("cloudflare", port)})
    monkeypatch.setattr(cloudflared_manager, "stop", lambda: tunnel.stop("cloudflare"))
    monkeypatch.setattr(tunnels, "_unsafe_reason", lambda port: None)  # 啟動前的檢查另外測試
    monkeypatch.setattr(tunnels, "_launched", None)
    monkeypatch.setattr(event_mode, "_machine_id", lambda: "this-machine")
    identify = leftover_process.identify  # 假的通道沒有程序：記成一個已經結束的
    monkeypatch.setattr(leftover_process, "identify", lambda pid: identify(pid) if pid else {"pid": 2**30, "started": "earlier"})
    state_file().unlink(missing_ok=True)
    tunnels.load()
    yield tunnel
    state_file().unlink(missing_ok=True)
    config.TUNNEL_STATE_LEGACY_FILE.unlink(missing_ok=True)
    tunnels.load()


def restart_service(fake):
    """服務關閉再啟動：通道程序跟著結束，記憶體狀態重新讀取。"""
    tunnels.shutdown()
    assert not any(fake.running.values())
    tunnels.load()


# ── A3 重開與中斷後恢復 ──────────────────────────────────────

@pytest.mark.parametrize("provider", ["ngrok", "cloudflare"])
def test_running_tunnel_comes_back_after_a_service_restart(fake, clock, provider):
    tunnels.start(provider, 8123, None)
    restart_service(fake)
    assert tunnels.status()["state"] == "retrying"
    tunnels.check()
    assert fake.starts == [(provider, 8123)] * 2
    status = tunnels.status()
    assert (status["provider"], status["state"], status["url_changed"]) == (provider, "running", False)


def test_manually_stopped_tunnel_stays_stopped(fake, clock):
    tunnels.start("ngrok", 8000, None)
    tunnels.stop("ngrok")
    assert not state_file().exists()
    restart_service(fake)
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"


def test_restart_on_another_port_needs_admin_again_then_uses_the_new_port(fake, clock, monkeypatch):
    tunnels.start("ngrok", 8000, None)
    monkeypatch.setattr(tunnels.sys, "argv", ["uvicorn", "app.main:app", "--port", "9001"])
    restart_service(fake)
    tunnels.check()
    assert fake.starts == [("ngrok", 8000)] and tunnels.status()["state"] == "unapproved"
    tunnels.start("ngrok", 9001, None)
    restart_service(fake)
    tunnels.check()
    assert fake.starts[-1] == ("ngrok", 9001) and len(fake.starts) == 3


@pytest.mark.parametrize("content", ["{", "[]", '{"provider": "other"}', '{"provider": null}'])
def test_unreadable_state_file_does_not_start_anything(fake, clock, content):
    write_state(content)
    tunnels.load()
    tunnels.check()
    assert fake.starts == [] and tunnels.status()["state"] == "stopped"


def test_unexpected_exit_retries_with_growing_delays_then_gives_up(fake, clock):
    tunnels.start("cloudflare", 8000, None)
    fake.running["cloudflare"] = False
    fake.fail = cloudflared_manager.CloudflaredError("no network")
    tunnels.check()  # 發現中斷
    waits = []
    for _ in range(len(config.TUNNEL_RETRY_DELAYS_SECONDS)):
        status = tunnels.status()
        assert status["state"] == "retrying"
        waits.append(status["retry_in"])
        before = len(fake.starts)
        clock.value += status["retry_in"] - 1
        tunnels.check()
        assert len(fake.starts) == before  # 時間還沒到
        clock.value += 1
        tunnels.check()
        assert len(fake.starts) == before + 1
    assert tuple(waits) == config.TUNNEL_RETRY_DELAYS_SECONDS
    status = tunnels.status()
    assert status["state"] == "failed" and status["last_error"] == "no network"
    clock.value += 100_000
    tunnels.check()
    assert len(fake.starts) == 1 + len(config.TUNNEL_RETRY_DELAYS_SECONDS)
    # 手動啟動後恢復正常
    fake.fail = None
    tunnels.start("cloudflare", 8000, None)
    status = tunnels.status()
    assert (status["state"], status["attempt"], status["last_error"]) == ("running", 0, None)


def test_recovery_reports_a_changed_address_until_started_again(fake, clock):
    tunnels.start("cloudflare", 8000, None)
    fake.running["cloudflare"] = False
    fake.url = "https://b.example.com"
    tunnels.check()
    clock.value += config.TUNNEL_RETRY_DELAYS_SECONDS[0]
    tunnels.check()
    assert tunnels.status()["url_changed"] is True
    restart_service(fake)
    tunnels.check()
    assert tunnels.status()["url_changed"] is True  # 網址沒有再變，但提醒還在
    tunnels.start("cloudflare", 8000, None)
    assert tunnels.status()["url_changed"] is False


def test_retry_count_resets_only_after_staying_up(fake, clock):
    tunnels.start("ngrok", 8000, None)
    for expected in (1, 2):  # 一啟動就斷：等待時間要繼續拉長
        fake.running["ngrok"] = False
        tunnels.check()
        clock.value += tunnels.status()["retry_in"]
        tunnels.check()
        assert tunnels.status()["attempt"] == expected
    clock.value += config.TUNNEL_STABLE_SECONDS
    tunnels.check()
    assert tunnels.status()["attempt"] == 0


def test_stopping_while_waiting_cancels_the_retry(fake, clock):
    tunnels.start("ngrok", 8000, None)
    fake.running["ngrok"] = False
    tunnels.check()
    tunnels.stop("ngrok")
    clock.value += 1000
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"


def test_lost_connection_is_shown_without_restarting_the_process(fake, clock):
    tunnels.start("ngrok", 8000, None)
    fake.connected = False
    tunnels.check()
    status = tunnels.status()
    assert status["state"] == "reconnecting" and status["public_url"] == fake.url
    assert len(fake.starts) == 1


def test_temporary_address_warning_depends_on_the_settings(fake, clock):
    tunnels.start("ngrok", 8000, None)
    assert tunnels.status()["temporary"] is True
    connection_settings.save_ngrok_domain("photo.example.com")
    assert tunnels.status()["temporary"] is False


def test_ngrok_log_lines_change_the_connection_state(monkeypatch):
    monkeypatch.setattr(ngrok_manager, "_tunnel", SimpleNamespace(public_url="https://x.ngrok.app"))
    monkeypatch.setattr(ngrok_manager, "_session_lost", False)
    say = lambda text: ngrok_manager._on_agent_log(SimpleNamespace(msg=text))  # noqa: E731
    assert ngrok_manager.is_connected()
    for lost in ("session closed, starting reconnect loop", "failed to reconnect session", "heartbeat timeout, terminating session"):
        say(lost)
        assert not ngrok_manager.is_connected() and ngrok_manager.is_active()
        say("join connections")
        assert not ngrok_manager.is_connected()
        say("client session established")
        assert ngrok_manager.is_connected()
    say(None)
    assert ngrok_manager.is_connected()


# ── 自動恢復的啟動授權 ───────────────────────────────────────

@pytest.fixture
def audits(monkeypatch):
    entries = []
    monkeypatch.setattr(app_state.audit_log, "record", lambda **entry: entries.append(entry))
    return entries


def _change_access(monkeypatch):
    real = app_state.setting
    monkeypatch.setattr(app_state, "setting", lambda key: ("10.0.0.0/8",) if key == "admin_allowed_networks" else real(key))


CHANGES = {
    "ngrok-token": ("ngrok", lambda _m: connection_settings.save_ngrok_token("another-token-value")),
    "ngrok-domain": ("ngrok", lambda _m: connection_settings.save_ngrok_domain("photo.example.com")),
    "ngrok-policy": ("ngrok", lambda _m: config.NGROK_TRAFFIC_POLICY_FILE.write_text("on_http_request: []\n", encoding="utf-8")),
    "ngrok-env-token": ("ngrok", lambda m: m.setenv("NGROK_AUTHTOKEN", "from-the-environment")),
    "cloudflare-mode": ("cloudflare", lambda _m: connection_settings.write_cloudflare_config({"mode": "token", "token": "t" * 30})),
    "cloudflare-hostname": ("cloudflare", lambda _m: connection_settings.write_cloudflare_config({"mode": "quick", "hostname": "a.example.com"})),
    "admin-access": ("ngrok", _change_access),
    "secure-cookies": ("cloudflare", lambda m: m.setattr(config, "SECURE_COOKIES", not config.SECURE_COOKIES)),
}


@pytest.mark.parametrize("stopped_first", [False, True], ids=["running", "service-stopped"])
@pytest.mark.parametrize("change", list(CHANGES))
def test_changed_settings_end_the_approval_even_when_changed_back(fake, clock, audits, monkeypatch, change, stopped_first):
    provider, apply = CHANGES[change]
    tunnels.start(provider, 8000, None)
    assert tunnels.status()["auto_recover"] is True
    if stopped_first:
        tunnels.shutdown()
    with monkeypatch.context() as patch:
        saved = {path: path.read_bytes() if path.exists() else None for path in (
            config.NGROK_CONFIG_FILE, config.NGROK_TRAFFIC_POLICY_FILE, config.CLOUDFLARE_CONFIG_FILE)}
        apply(patch)
        if stopped_first:
            tunnels.load()
        tunnels.check()
        status = tunnels.status()
        assert status["auto_recover"] is False
        assert status["state"] == ("unapproved" if stopped_first else "running")  # 執行中的不中斷
    for path, content in saved.items():
        path.unlink(missing_ok=True) if content is None else path.write_bytes(content)
    restart_service(fake)
    clock.value += 10_000
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "unapproved"
    assert [entry["action"] for entry in audits] == ["對外通道的啟動授權失效"]
    tunnels.start(provider, 8000, None)  # admin 重新確認後恢復正常
    restart_service(fake)
    tunnels.check()
    assert len(fake.starts) == 3 and tunnels.status()["state"] == "running"


def _disk_error(*_args):
    raise OSError("磁碟無法寫入")


@pytest.mark.parametrize("change", list(CHANGES))
def test_change_undone_between_two_checks_still_ends_the_approval(fake, clock, monkeypatch, change):
    """儲存設定的當下就失效，不等下一次定時檢查。"""
    provider, apply = CHANGES[change]
    tunnels.start(provider, 8000, None)
    paths = (config.NGROK_CONFIG_FILE, config.NGROK_TRAFFIC_POLICY_FILE, config.CLOUDFLARE_CONFIG_FILE)
    saved = {path: path.read_bytes() if path.exists() else None for path in paths}
    tunnels.settings_saved()  # 儲存了相同的內容：不算改變
    assert tunnels.status()["auto_recover"] is True
    with monkeypatch.context() as patch:
        apply(patch)
        tunnels.settings_saved()
    for path, content in saved.items():
        path.unlink(missing_ok=True) if content is None else path.write_bytes(content)
    tunnels.settings_saved()
    restart_service(fake)
    clock.value += 10_000
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "unapproved"


@pytest.mark.parametrize("recovering", [False, True], ids=["admin-start", "recovery"])
def test_change_undone_during_a_start_is_not_approved(fake, clock, recovering):
    def change_and_undo():
        for token in ("another-token-value", "ngrok-token-value"):
            connection_settings.save_ngrok_token(token)
            tunnels.settings_saved()

    if recovering:
        tunnels.start("ngrok", 8000, None)
        restart_service(fake)
    fake.on_start = change_and_undo
    if recovering:
        tunnels.check()
        assert not fake.running["ngrok"] and tunnels.status()["state"] == "unapproved"
    else:
        tunnels.start("ngrok", 8000, None)
        assert tunnels.status()["auto_recover"] is False


def test_settings_that_cannot_be_compared_end_the_approval(fake, monkeypatch):
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        patch.setattr(tunnels, "_digest", _disk_error)
        tunnels.settings_saved()
    assert tunnels.status()["auto_recover"] is False


@pytest.mark.parametrize("provider, api", [("ngrok", NGROK_API), ("cloudflare", CF_API)])
def test_stop_that_cannot_be_recorded_still_stops_and_says_so(admin, fake, clock, monkeypatch, provider, api):
    """磁碟上還是舊的紀錄：通道要停、操作的人要知道、後台持續警告，恢復後自動補寫。"""
    tunnels.start(provider, 8000, None)
    with monkeypatch.context() as patch:
        for name in ("delete_file", "replace_file"):  # 停止時先寫入「已經停止」，程序結束後才刪除
            patch.setattr(private_dir, name, _disk_error)
        refused = admin.post(f"{api}/stop")
        assert refused.status_code == 500 and "已停止，但停止的紀錄無法寫入磁碟" in refused.json()["detail"]
        assert not fake.running[provider] and state_file().exists()
        tunnels.check()
        assert admin.get(STATUS).json()["unsaved"] is True
        assert admin.post(f"{api}/stop").status_code == 500  # 再按一次也不能說成功
    tunnels.check()
    assert tunnels.status()["unsaved"] is False and not state_file().exists()
    restart_service(fake)
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"


def test_old_record_that_cannot_be_deleted_does_not_keep_the_approval(fake, clock, monkeypatch):
    tunnels.start("ngrok", 8000, None)
    config.TUNNEL_STATE_LEGACY_FILE.mkdir()  # unlink 會失敗
    try:
        tunnels.stop("ngrok")
        assert not state_file().exists() and tunnels.status()["unsaved"] is False
    finally:
        config.TUNNEL_STATE_LEGACY_FILE.rmdir()


@pytest.mark.parametrize("when", ["before", "after"])
def test_recovery_that_cannot_confirm_the_approval_leaves_nothing_running(fake, clock, monkeypatch, audits, when):
    tunnels.start("ngrok", 8000, None)
    restart_service(fake)
    real, broken = tunnels._digest, []

    def digest(*args):
        if broken:
            raise OSError("讀不到設定")
        return real(*args)

    monkeypatch.setattr(tunnels, "_digest", digest)
    if when == "before":
        monkeypatch.setattr(tunnels, "_unsafe_reason", lambda port: broken.append(1))
    else:
        fake.on_start = lambda: broken.append(1)
    tunnels.check()
    assert not fake.running["ngrok"] and len(fake.starts) == (1 if when == "before" else 2)
    assert tunnels.status()["state"] == "retrying" and audits[-1]["status"] == 500
    broken.clear()
    monkeypatch.setattr(tunnels, "_unsafe_reason", lambda port: None)
    fake.on_start = None
    clock.value += 10_000
    tunnels.check()
    assert tunnels.status()["state"] == "running"


def test_settings_that_stay_unreadable_use_up_the_retries(fake, clock, monkeypatch, audits, caplog):
    """每次檢查的第一個比對就失敗：同樣要間隔重試、寫入操作紀錄，最後停止。"""
    tunnels.start("ngrok", 8000, None)
    restart_service(fake)
    with monkeypatch.context() as patch:
        patch.setattr(tunnels, "_digest", _disk_error)
        for _ in range(3):
            tunnels.check()
        assert tunnels.status()["attempt"] == 1  # 5 秒檢查一次，但要等間隔才算下一次
        for _ in range(30):
            clock.value += 1000
            tunnels.check()
        status = tunnels.status()
        assert status["state"] == "failed" and status["last_error"] and len(fake.starts) == 1
        assert len(audits) == status["max_attempts"] and {entry["status"] for entry in audits} == {500}
        assert caplog.text.count("無法確認 ngrok 的設定") == 1


def test_unreadable_settings_do_not_interrupt_a_running_tunnel(fake, clock, monkeypatch):
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        patch.setattr(tunnels, "_digest", _disk_error)
        tunnels.check()
        assert tunnels.status()["state"] == "running"
    tunnels.check()
    assert tunnels.status()["auto_recover"] is True


def test_reconfirming_keeps_the_connection_but_not_with_other_credentials(fake, clock, monkeypatch):
    tunnels.start("ngrok", 8000, None)
    _change_access(monkeypatch)
    tunnels.check()
    assert tunnels.status()["auto_recover"] is False
    tunnels.start("ngrok", 8000, None)  # 通道本身的設定沒變：不必中斷
    assert tunnels.status()["auto_recover"] is True and fake.running["ngrok"]
    connection_settings.save_ngrok_token("another-token-value")
    with pytest.raises(tunnels.TunnelError) as error:  # 執行中的還是舊憑證，不能當成已核准新憑證
        tunnels.start("ngrok", 8000, None)
    assert error.value.status == 409 and "先停止再啟動" in str(error.value) and fake.running["ngrok"]


def test_reconfirming_needs_the_saved_rules_to_be_in_effect(admin, fake, clock, monkeypatch):
    """新的防護規則存檔了，但沒有套用到執行中的 ngrok：重新確認時要套用成功才算核准，也不能說已套用。"""
    rules = "on_http_request:\n  - actions:\n      - type: deny\n"
    tunnels.start("ngrok", 80, None)  # 和測試用戶端連線的埠相同
    config.NGROK_TRAFFIC_POLICY_FILE.write_text(rules, encoding="utf-8")
    tunnels.settings_saved()
    applied = []

    def update(policy):
        applied.append(policy)
        if len(applied) == 1:
            raise RuntimeError("ngrok 拒絕更新")

    monkeypatch.setattr(ngrok_manager, "update_traffic_policy", update)
    refused = admin.post(f"{NGROK_API}/start", json={})
    assert refused.status_code == 409 and "防護規則無法套用" in refused.json()["detail"]
    assert fake.running["ngrok"] and tunnels.status()["auto_recover"] is False
    assert admin.post(f"{NGROK_API}/start", json={}).status_code == 200
    assert applied[-1] and tunnels.status()["auto_recover"] is True


def test_record_from_a_backup_or_an_older_version_never_starts_a_tunnel(fake, clock):
    assert not state_file().is_relative_to(config.STORAGE_DIR)  # 不在 storage，備份帶不走
    config.TUNNEL_STATE_LEGACY_FILE.write_text(json.dumps({"provider": "ngrok", "port": 8000, "approval": {"salt": "a", "digest": "b"}}))
    tunnels.load()
    clock.value += 10_000
    tunnels.check()
    assert fake.starts == [] and tunnels.status()["state"] == "unapproved"
    tunnels.stop("ngrok")
    assert not config.TUNNEL_STATE_LEGACY_FILE.exists() and tunnels.status()["state"] == "stopped"


def test_record_without_a_valid_approval_does_not_start(fake, clock):
    for approval in (None, {}, {"salt": "a", "digest": "b"}, {"salt": 1, "digest": 2},
                     {"salt": "鹽" * 32, "digest": "指" * 64}, {"salt": "a" * 32, "digest": "b" * 63}, ["a"], "a"):
        write_state(json.dumps({"provider": "ngrok", "port": 8000, "approval": approval}))
        tunnels.load()
        tunnels.check()
        assert fake.starts == [] and tunnels.status()["state"] == "unapproved", approval


def test_state_file_holds_no_credentials(fake):
    connection_settings.write_cloudflare_config({"mode": "token", "token": "c" * 40})
    for provider, token in (("ngrok", "ngrok-token-value"), ("cloudflare", "c" * 40)):
        tunnels.start(provider, 8000, None)
        assert token not in state_file().read_text()
        tunnels.stop(provider)


def test_settings_changed_while_recovering_stop_the_new_tunnel(fake, clock):
    tunnels.start("ngrok", 8000, None)
    restart_service(fake)
    fake.on_start = lambda: connection_settings.save_ngrok_token("another-token-value")
    tunnels.check()
    assert not fake.running["ngrok"] and tunnels.status()["state"] == "unapproved"


def test_confirming_again_wins_over_a_check_that_saw_the_old_settings(fake, clock, monkeypatch):
    """背景檢查比對完舊授權時 admin 剛好重新確認：不可把新的授權清掉。"""
    tunnels.start("ngrok", 8000, None)
    _change_access(monkeypatch)
    gate = Gate(monkeypatch, tunnels, "_end_approval")
    interrupt(gate, tunnels.check, lambda: tunnels.start("ngrok", 8000, None))
    assert tunnels.status()["auto_recover"] is True


def test_recovery_results_are_audited_without_secrets(fake, clock, audits):
    tunnels.start("ngrok", 8000, None)
    restart_service(fake)
    app_state.log_redactor.invalidate_secrets()
    fake.fail = RuntimeError("agent rejected ngrok-token-value")
    tunnels.check()
    fake.fail = None
    clock.value += tunnels.status()["retry_in"]
    tunnels.check()
    assert [(e["actor"], e["action"], e["status"]) for e in audits] == [
        ("(系統)", "自動恢復對外通道", 500), ("(系統)", "自動恢復對外通道", 200)]
    assert audits[0]["detail"]["reason"].startswith("agent rejected") and "ngrok-token-value" not in str(audits)
    assert "ngrok-token-value" not in str(tunnels.status())


def test_unexpected_error_while_recovering_counts_as_an_attempt(fake, clock, monkeypatch, audits):
    tunnels.start("ngrok", 8000, None)
    restart_service(fake)
    monkeypatch.setattr(ngrok_manager, "start_tunnel", lambda *_a: {}["missing"])
    tunnels.check()
    status = tunnels.status()
    assert (status["state"], status["attempt"], len(audits)) == ("retrying", 1, 1)


UNSAFE = {
    "damaged-access-settings": lambda m: m.setattr(persistence, "damaged_files", lambda: [config.SYSTEM_SETTINGS_FILE.name]),
    "admin-without-mfa": lambda m: m.setattr(mfa_accounts, "is_enabled", lambda name: False),
    "accounts-unreadable": lambda m: m.setattr(mfa_accounts, "is_enabled", _unreadable),
    "master-key": lambda m: m.setattr(mfa_accounts, "key_problem", lambda: "missing"),
    "private-folder": lambda m: m.setattr(mfa_accounts, "storage_problem", lambda: "permissions"),
    "service-not-answering": lambda m: m.setattr(tunnels, "_service_responds", lambda port: False),
}


def _unreadable(_name):
    raise auth.AccountsUnavailableError("x")


@pytest.mark.parametrize("problem", list(UNSAFE))
def test_nothing_is_opened_while_a_safety_check_fails(fake, clock, audits, monkeypatch, problem):
    tunnels.start("ngrok", 8000, None)
    restart_service(fake)
    monkeypatch.setattr(tunnels, "_unsafe_reason", _real_unsafe_reason)
    monkeypatch.setattr(mfa_accounts, "is_enabled", lambda name: True)
    monkeypatch.setattr(tunnels, "_service_responds", lambda port: True)
    with monkeypatch.context() as patch:
        UNSAFE[problem](patch)
        tunnels.check()
        assert len(fake.starts) == 1 and tunnels.status()["state"] == "retrying"
        assert "啟動前的檢查沒有通過" in tunnels.status()["last_error"] and audits[-1]["status"] == 500
    clock.value += tunnels.status()["retry_in"]
    tunnels.check()
    assert fake.running["ngrok"] and audits[-1]["status"] == 200


_real_unsafe_reason = tunnels._unsafe_reason


@pytest.mark.parametrize("status, body, ours", [
    (200, b'{"status":"live"}', True), (200, b"another program", False), (404, b'{"status":"live"}', False)])
def test_only_this_service_on_the_port_counts_as_ready(status, body, ours):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert tunnels._service_responds(server.server_port) is ours
    finally:
        server.shutdown()
        server.server_close()
    assert tunnels._service_responds(server.server_port) is False


def test_live_route_answers_what_the_check_expects():
    response = TestClient(main.app).get(config.HEALTH_LIVE_ROUTE)
    assert (response.status_code, response.json()) == (200, {"status": "live"})


# ── H19 重複操作、重置與關閉 ─────────────────────────────────

def test_only_one_operation_at_a_time(fake):
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        release.wait(5)

    fake.on_start = slow
    worker = threading.Thread(target=tunnels.start, args=("ngrok", 8000, None))
    worker.start()
    try:
        assert entered.wait(5)
        assert tunnels.status()["state"] == "starting"
        for action in (lambda: tunnels.start("cloudflare", 8000, None), lambda: tunnels.stop("ngrok")):
            with pytest.raises(tunnels.TunnelError) as error:
                action()
            assert error.value.status == 409
        tunnels.check()  # 自動恢復也不能插隊
    finally:
        release.set()
        worker.join(5)
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "running"


def test_reset_during_start_does_not_leave_a_tunnel_running(fake):
    fake.on_start = lambda: tunnels.forget("ngrok")
    with pytest.raises(tunnels.TunnelError):
        tunnels.start("ngrok", 8000, None)
    assert not fake.running["ngrok"]
    assert tunnels.status()["state"] == "stopped" and not state_file().exists()


@pytest.mark.parametrize("end", ["reset", "shutdown"])
def test_reset_or_shutdown_before_the_start_is_recorded_wins(fake, clock, monkeypatch, end):
    """通道已經啟動、正要記住時重置或關閉服務：不可在之後又寫回啟動授權。"""
    gate = Gate(monkeypatch, auth, "commit", 2)  # 第 1 次是啟動前的確認，第 2 次是記住
    failed = []

    def start():
        try:
            tunnels.start("ngrok", 8000, None)
        except tunnels.TunnelError as error:
            failed.append(error.status)

    interrupt(gate, start, (lambda: tunnels.forget("ngrok")) if end == "reset" else tunnels.shutdown)
    assert failed == [409] and not fake.running["ngrok"] and not state_file().exists()
    clock.value += 10_000
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"


def test_restore_keeps_the_current_tunnel_not_the_one_in_the_backup(fake, monkeypatch, tmp_path):
    tunnels.start("ngrok", 8000, None)
    config.TUNNEL_STATE_LEGACY_FILE.write_text(json.dumps({"provider": "cloudflare", "port": 8000}))
    monkeypatch.setattr(auth, "init", lambda _path: None)
    monkeypatch.setattr(connection_settings, "reload_line_bot", lambda: False)
    restore_flow._reload_state_after_restore()
    assert json.loads(state_file().read_text())["provider"] == "ngrok"
    assert not config.TUNNEL_STATE_LEGACY_FILE.exists()


# ── API：A4 狀態、C5 清除、C6 環境變數 ───────────────────────

@pytest.fixture
def admin(fake, monkeypatch):
    monkeypatch.setattr(auth, "_sessions", {})
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, operator_session())
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    return client


def test_status_polling_does_not_extend_the_session(admin):
    assert TestClient(main.app).get(STATUS).status_code == 401
    session = next(iter(auth._sessions.values()))
    before = session.get("last_seen_at")
    body = admin.get(STATUS).json()
    assert body["state"] == "stopped" and body["checked_at"] > 0
    assert session.get("last_seen_at") == before


def test_credentials_can_be_cleared_only_while_stopped(admin, fake, clock):
    connection_settings.write_cloudflare_config({"mode": "token", "token": "t" * 30, "hostname": "photo.example.com"})
    for api, provider, path in ((NGROK_API, "ngrok", config.NGROK_CONFIG_FILE),
                                (CF_API, "cloudflare", config.CLOUDFLARE_CONFIG_FILE)):
        assert admin.get(f"{api}/status").json()["has_stored"] is True
        assert admin.post(f"{api}/start", json={}).status_code == 200
        assert admin.delete(f"{api}/config").status_code == 409
        fake.running[provider] = False  # 中斷、等待重試時也不能清除
        assert admin.delete(f"{api}/config").status_code == 409
        assert admin.post(f"{api}/stop").status_code == 200
        assert admin.delete(f"{api}/config").status_code == 200
        assert not path.exists()
        body = admin.get(f"{api}/status").json()
        assert body["has_stored"] is False and body["has_token"] is False
    assert admin.post(f"{NGROK_API}/start", json={}).status_code == 400


def test_sub_account_cannot_clear_credentials(admin, monkeypatch):
    monkeypatch.setattr(auth, "validate_session", lambda _token, touch=True: "alice")
    for url in (f"{NGROK_API}/config", f"{CF_API}/config", f"{config.API_ADMIN_PREFIX}/line/config"):
        assert admin.delete(url).status_code == 403


def test_values_from_the_environment_are_locked(admin, monkeypatch):
    monkeypatch.setenv("NGROK_AUTHTOKEN", "from-env")
    monkeypatch.setenv("NGROK_DOMAIN", "env.example.com")
    body = admin.get(f"{NGROK_API}/status").json()
    assert body["token_from_env"] and body["domain_from_env"] and body["domain"] == "env.example.com"
    assert admin.post(f"{NGROK_API}/token", json={"auth_token": "x"}).status_code == 409
    assert admin.post(f"{NGROK_API}/domain", json={"domain": "x.example.com"}).status_code == 409
    assert connection_settings._read_ngrok_config() == {"auth_token": "ngrok-token-value"}


def test_status_polling_is_not_written_to_the_log_file():
    assert STATUS in app_state.log_store._skip_access_paths


def test_admin_page_uses_the_shared_tunnel_status():
    page = web.get_html("admin.html")
    assert "/api/admin/tunnel/status" in page and "public_base_url || window.location.origin" in page
