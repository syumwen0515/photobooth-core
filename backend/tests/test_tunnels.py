"""外網通道的自動恢復、重試、狀態與重複操作（app/tunnels.py），以模擬的通道程序測試。"""

import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import (
    app_state, auth, cloudflared_manager, config, connection_settings, main, ngrok_manager, restore_flow, tunnels, web,
)
from mfa_helpers import operator_session

NGROK_API = f"{config.API_ADMIN_PREFIX}/ngrok"
CF_API = f"{config.API_ADMIN_PREFIX}/cloudflare"
STATUS = config.API_ADMIN_TUNNEL_STATUS_ROUTE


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
    now = SimpleNamespace(value=1000.0)
    # 只換掉這個模組的時鐘：再次驗證的期限也用單調時鐘，在剛開機的主機上會變成過期
    monkeypatch.setattr(tunnels, "time", SimpleNamespace(monotonic=lambda: now.value, time=time.time))
    return now


@pytest.fixture
def fake(tmp_path, monkeypatch):
    for name in ("NGROK_AUTHTOKEN", "NGROK_AUTH_TOKEN", "NGROK_DOMAIN", "CLOUDFLARE_TUNNEL_TOKEN",
                 "CLOUDFLARE_TUNNEL_HOSTNAME", "PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tunnels.sys, "argv", ["uvicorn"])
    for name in ("TUNNEL_STATE_FILE", "NGROK_CONFIG_FILE", "NGROK_TRAFFIC_POLICY_FILE", "CLOUDFLARE_CONFIG_FILE"):
        monkeypatch.setattr(config, name, tmp_path / getattr(config, name).name)
    connection_settings.save_ngrok_token("ngrok-token-value")
    tunnel = FakeTunnel()
    monkeypatch.setattr(ngrok_manager, "is_active", lambda: tunnel.running["ngrok"])
    monkeypatch.setattr(ngrok_manager, "is_connected", lambda: tunnel.running["ngrok"] and tunnel.connected)
    monkeypatch.setattr(ngrok_manager, "get_tunnel_url", lambda: tunnel.url if tunnel.running["ngrok"] else None)
    monkeypatch.setattr(ngrok_manager, "start_tunnel", lambda port, *_a: tunnel.start("ngrok", port))
    monkeypatch.setattr(ngrok_manager, "stop_tunnel", lambda: tunnel.stop("ngrok"))
    monkeypatch.setattr(cloudflared_manager, "is_running", lambda: tunnel.running["cloudflare"])
    monkeypatch.setattr(cloudflared_manager, "is_active", lambda: tunnel.running["cloudflare"] and tunnel.connected)
    monkeypatch.setattr(cloudflared_manager, "get_tunnel_url", lambda: tunnel.url if tunnel.running["cloudflare"] else None)
    monkeypatch.setattr(cloudflared_manager, "refresh_connection", lambda: None)
    monkeypatch.setattr(cloudflared_manager, "start",
                        lambda port, *_a: {"public_url": tunnel.start("cloudflare", port)})
    monkeypatch.setattr(cloudflared_manager, "stop", lambda: tunnel.stop("cloudflare"))
    tunnels.load()
    yield tunnel
    config.TUNNEL_STATE_FILE.unlink(missing_ok=True)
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
    assert not config.TUNNEL_STATE_FILE.exists()
    restart_service(fake)
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"


def test_restart_on_another_port_uses_the_new_port(fake, clock, monkeypatch):
    tunnels.start("ngrok", 8000, None)
    monkeypatch.setattr(tunnels.sys, "argv", ["uvicorn", "app.main:app", "--port", "9001"])
    restart_service(fake)
    tunnels.check()
    assert fake.starts[-1] == ("ngrok", 9001)


@pytest.mark.parametrize("content", ["{", "[]", '{"provider": "other"}', '{"provider": null}'])
def test_unreadable_state_file_does_not_start_anything(fake, clock, content):
    config.TUNNEL_STATE_FILE.write_text(content)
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
    assert tunnels.status()["state"] == "stopped" and not config.TUNNEL_STATE_FILE.exists()


def test_restore_keeps_the_current_tunnel_not_the_one_in_the_backup(fake, monkeypatch, tmp_path):
    tunnels.start("ngrok", 8000, None)
    config.TUNNEL_STATE_FILE.write_text(json.dumps({"provider": "cloudflare", "port": 8000}))
    monkeypatch.setattr(auth, "init", lambda _path: None)
    monkeypatch.setattr(connection_settings, "reload_line_bot", lambda: False)
    restore_flow._reload_state_after_restore()
    assert json.loads(config.TUNNEL_STATE_FILE.read_text())["provider"] == "ngrok"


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
