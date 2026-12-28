"""舊的通道程序認不出來，或屬於另一份安裝時：一般啟動一律拒絕，admin 看過風險並重新驗證後才能例外啟動（app/tunnels.py）。"""
import json

import pytest
from fastapi.testclient import TestClient

from app import auth, config, leftover_process, main, mfa_tickets, tunnels
from mfa_helpers import next_code, operator_session
from test_tunnel_policy import EVENT_API, PASSWORD, _no_notice, child, crash, later, passwords, record  # noqa: F401
from test_tunnel_records import _break_everything, _break_folder, _no_revoked_note  # noqa: F401
from test_tunnels import CF_API, NGROK_API, STATUS, admin, audits, clock, fake, restart_service, write_state  # noqa: F401

# ruff: noqa: F811
START_API, DISMISS_API = config.API_ADMIN_TUNNEL_EXCEPTION_ROUTE, config.API_ADMIN_TUNNEL_LEFTOVER_ROUTE
ORDINARY = {"ngrok": f"{NGROK_API}/start", "cloudflare": f"{CF_API}/start"}
KINDS = ["unidentified", "foreign"]
MAY_RUN = "可能仍然對外開放"


def _leave(fake, child, *kinds, **broken):
    """服務當掉後留下的紀錄；child 是真正在執行的程序，每一種紀錄都指向它。"""
    known = {"provider": "ngrok", **leftover_process.identify(child.pid)}
    ours = tunnels.event_mode.installation()
    changes = {"unidentified": {"owner": ours, "started": None}, "foreign": {"owner": "another-installation"}, "own": {"owner": ours}}
    tunnels.start("ngrok", 8000, None)
    data = record()
    data.update(process=None, leftovers=[{**known, **changes[kind], **broken} for kind in kinds])
    write_state(json.dumps(data))
    fake.starts.clear()
    crash(fake)


@pytest.fixture(params=KINDS)
def left(request, fake, clock, child, passwords):
    _leave(fake, child, request.param)
    return request.param


def _send(client, url=START_API, **changes):
    body = {"leftover_state": tunnels.leftover_state(), "password": PASSWORD,
            "code": changes["code"] if "code" in changes else next_code(), **changes}
    if url == START_API:
        body.setdefault("provider", "ngrok")
    return client.post(url, json={key: value for key, value in body.items() if value is not None})


def _facts():
    return tunnels._wanted, tunnels._approval, tunnels._blocked, list(tunnels._leftovers), record()


# ── 一般啟動 ─────────────────────────────────────────────────

def test_ordinary_start_is_unchanged_without_an_old_process(admin, fake, clock, child):
    """沒有舊程序，或已經確認結束（即使紀錄屬於另一份安裝）：照常啟動，也有自動恢復的授權。"""
    _leave(fake, child, "foreign", "own")
    assert child.wait(timeout=10) is not None  # 這份安裝自己的紀錄：重新啟動時已經結束它
    tunnels.check()
    status = admin.get(STATUS).json()
    assert status["leftover"] is False and status["leftover_state"] is None
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 200
    assert fake.running["ngrok"] and tunnels.status()["auto_recover"] is True


@pytest.mark.parametrize("provider", list(ORDINARY))
def test_ordinary_start_is_not_a_consent(admin, fake, left, child, provider):
    """10 分鐘內已經再次驗證過也一樣：拒絕、說明風險，警告留著，什麼都沒有改變。"""
    before = _facts()
    for _ in range(2):
        refused = admin.post(ORDINARY[provider], json={})
        assert refused.status_code == 409
        assert "例外啟動" in refused.json()["detail"] and MAY_RUN in refused.json()["detail"]
    assert _facts() == before and fake.starts == [] and child.poll() is None
    status = admin.get(STATUS).json()
    assert status["leftover"] is True and status["leftover_kinds"] == {"unidentified": 0, "foreign": 0, "own": 0, left: 1}


@pytest.mark.parametrize("others", [[], KINDS])
def test_identified_process_of_ours_can_never_be_overridden(admin, fake, clock, child, passwords, monkeypatch, others):
    monkeypatch.setattr(leftover_process, "end", lambda one: leftover_process.FAILED if one else leftover_process.GONE)
    _leave(fake, child, "own", *others)
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 409
    state = admin.get(STATUS).json()["leftover_state"]
    assert (state is None) is (not others)  # 只有這份安裝自己的時，沒有可以確認的東西
    code = next_code()
    refused = _send(admin, code=code, leftover_state=state or "0" * 64)
    assert refused.status_code == 409 and MAY_RUN in refused.json()["detail"] and fake.starts == []
    if others:  # 解除其他的警告後仍然不能啟動；上面被拒絕時沒有用掉驗證碼
        assert _send(admin, DISMISS_API, code=code).status_code == 200
    assert tunnels.leftover_kinds() == {"unidentified": 0, "foreign": 0, "own": 1}
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 409 and fake.starts == []


# ── 例外啟動 ─────────────────────────────────────────────────

@pytest.mark.parametrize("provider", list(ORDINARY))
def test_exception_start_keeps_the_warning_and_gives_no_right_to_recover(admin, fake, clock, left, child, audits, provider):
    started = _send(admin, provider=provider)
    assert started.status_code == 200 and started.json()["public_url"] == fake.url
    assert [start[0] for start in fake.starts] == [provider]
    status = admin.get(STATUS).json()
    assert (status["state"], status["leftover"], status["auto_recover"], status["blocked"]) == ("running", True, False, "exception")
    assert status["event_unavailable"] == "exception" and status["mode"] == "safe"
    assert record()["approval"] is None and child.poll() is None
    # 活動模式與「恢復自動重新連線」都不能繞過
    assert admin.post(EVENT_API, json={"minutes": 60, "password": PASSWORD, "code": next_code()}).status_code == 409
    assert admin.post(ORDINARY[provider], json={}).status_code == 409
    assert tunnels.status()["auto_recover"] is False
    # 執行中斷線
    fake.running[provider] = False
    starts = len(fake.starts)
    for _ in range(3):
        tunnels.check()
        later(clock, 600)
    assert len(fake.starts) == starts
    entry = next(entry for entry in audits if entry["action"].startswith("例外啟動"))
    assert (entry["actor"], entry["status"]) == ("admin", 200)
    assert entry["detail"] == {"provider": tunnels.LABELS[provider], "unidentified": 0, "foreign": 0, left: 1, "method": "驗證碼"}


@pytest.mark.parametrize("how", ["crash", "clean"])
def test_restart_does_not_reuse_the_exception(admin, fake, left, how):
    old = tunnels.leftover_state()
    assert _send(admin).status_code == 200
    (crash if how == "crash" else restart_service)(fake)
    starts = len(fake.starts)
    tunnels.check()
    status = tunnels.status()
    assert len(fake.starts) == starts and status["leftover"] is True and status["auto_recover"] is False
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 409
    assert _send(admin, leftover_state=old).status_code == 409
    assert len(fake.starts) == starts


def test_each_exception_covers_one_start(admin, fake, left):
    state = tunnels.leftover_state()
    assert _send(admin).status_code == 200
    fake.running["ngrok"] = False
    assert _send(admin, leftover_state=state).status_code == 409 and len(fake.starts) == 1
    assert _send(admin).status_code == 200


@pytest.mark.parametrize("url", [START_API, DISMISS_API])
def test_only_admin(fake, left, monkeypatch, url):
    monkeypatch.setattr(auth, "_sessions", {})
    auth.add_account("helper", "helper-password-1")
    try:
        client = TestClient(main.app)
        assert client.post(url, json={}).status_code in (401, 403)
        client.cookies.set(config.SESSION_COOKIE_NAME, operator_session("helper"))
        client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
        before = _facts()
        assert _send(client, url, code="123456").status_code == 403
        assert _facts() == before and fake.starts == []
    finally:
        auth.delete_account("helper")


@pytest.mark.parametrize("url", [START_API, DISMISS_API])
def test_needs_the_password_and_a_new_code_every_time(admin, fake, left, url):
    """這次登入已經在 10 分鐘內通過「連線」範圍的再次驗證，仍然不能沿用。"""
    assert mfa_tickets._step_ups
    before = _facts()
    for missing in ({"code": None}, {"code": ""}):
        refused = _send(admin, url, **missing)
        assert refused.status_code == 403 and refused.json()["reason"] == "step_up_required"
    assert _send(admin, url, password=None).status_code == 400
    assert _send(admin, url, password="wrong").status_code in (401, 403)
    assert _send(admin, url, code="000000x").status_code in (400, 401, 403)
    used = next_code()
    assert admin.post("/api/admin/step-up", json={"scope": "connections", "password": PASSWORD, "code": used}).status_code == 200
    assert _send(admin, url, code=used).status_code != 200
    assert _facts() == before and fake.starts == []
    assert _send(admin, url).status_code == 200


# ── 狀態改變 ─────────────────────────────────────────────────

def _another():
    tunnels._leftovers.append({"provider": "cloudflare", "owner": None, "pid": 5, "started": None})


@pytest.mark.parametrize("url", [START_API, DISMISS_API])
def test_changed_state_needs_a_new_confirmation(admin, fake, left, url):
    state, code = tunnels.leftover_state(), next_code()
    _another()
    before = _facts()
    refused = _send(admin, url, leftover_state=state, code=code)
    assert refused.status_code == 409 and "重新確認" in refused.json()["detail"]
    assert _facts() == before and fake.starts == []
    assert _send(admin, url, code=code).status_code == 200  # 重新確認；上面沒有用掉驗證碼


@pytest.mark.parametrize("url", [START_API, DISMISS_API])
def test_state_that_changes_during_the_verification(admin, fake, left, monkeypatch, url):
    def changed(_name, password, _scope=None):
        _another()
        return password == PASSWORD

    monkeypatch.setattr(auth, "verify_credentials", changed)
    assert _send(admin, url).status_code == 409
    assert fake.starts == [] and len(tunnels._leftovers) == 2


def test_state_that_changes_while_the_tunnel_starts(admin, fake, left):
    fake.on_start = _another
    refused = _send(admin)
    assert refused.status_code == 409 and "重新確認" in refused.json()["detail"]
    assert not fake.running["ngrok"] and len(tunnels._leftovers) == 2 and tunnels.status()["auto_recover"] is False


def test_old_process_that_ended_needs_no_exception(admin, fake, clock, child, passwords):
    _leave(fake, child, "foreign")
    state = tunnels.leftover_state()
    child.kill()
    child.wait()
    assert _send(admin, leftover_state=state).status_code == 409 and fake.starts == []
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 200
    assert tunnels.status()["auto_recover"] is True and tunnels.status()["leftover"] is False


@pytest.mark.parametrize("state", ["", "x", "g" * 64, None, "0" * 65])
def test_malformed_confirmation(admin, fake, left, state):
    assert _send(admin, leftover_state=state).status_code == 422 and fake.starts == []


# ── 解除警告 ─────────────────────────────────────────────────

def test_dismissing_only_forgets_the_record(admin, fake, left, child, audits):
    """解除之後恢復一般流程：執行中的例外啟動可以重新確認，並取得自動恢復的授權。"""
    assert _send(admin).status_code == 200
    assert _send(admin, DISMISS_API).json() == {"saved": True}
    assert child.poll() is None and record()["leftovers"] == [] and fake.running["ngrok"]
    status = tunnels.status()
    assert status["leftover"] is False and status["auto_recover"] is False and status["blocked"] == "exception"
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 200
    assert tunnels.status()["auto_recover"] is True and len(fake.starts) == 2
    entry = next(entry for entry in audits if entry["action"].startswith("解除舊通道"))
    assert entry["detail"] == {"unidentified": 0, "foreign": 0, left: 1, "method": "驗證碼", "record": "已寫入磁碟"}
    crash(fake)
    assert child.poll() is None and tunnels.status()["leftover"] is False  # 重開後也不會再出現
    assert _send(admin, DISMISS_API, leftover_state="0" * 64).status_code == 409  # 已經沒有可以解除的


@pytest.mark.parametrize("break_disk", [_break_folder, _break_everything])
def test_dismissal_that_reaches_no_disk_says_so(admin, fake, left, monkeypatch, audits, break_disk):
    with monkeypatch.context() as patch:
        break_disk(patch)
        assert _send(admin, DISMISS_API).json() == {"saved": False}
        assert tunnels.status()["leftover"] is False
        assert audits[-1]["detail"]["record"] == "無法寫入磁碟"
        crash(fake)
    assert not fake.running["ngrok"]


@pytest.mark.parametrize("broken", [{"started": 5}, {"started": ["x"]}, {"pid": None}, {"pid": "12"}, {"pid": -1}, {"owner": None}, {"owner": 7}])
def test_incomplete_record_of_ours_can_be_dismissed(admin, fake, clock, child, passwords, broken):
    """紀錄缺一部分就永遠無法確認：不能當成這份安裝自己的程序而一直擋下去。"""
    _leave(fake, child, "own", **broken)
    assert tunnels.leftover_kinds()["own"] == 0 and tunnels.status()["leftover_state"] and child.poll() is None
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 409
    assert _send(admin, DISMISS_API).status_code == 200
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 200


def test_damaged_record_does_not_lock_the_system(admin, fake, clock, passwords):
    config.TUNNEL_PROCESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.TUNNEL_PROCESS_FILE.write_text("{", encoding="utf-8")
    tunnels.load()
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 409
    assert _send(admin, DISMISS_API).json() == {"saved": True} and not config.TUNNEL_PROCESS_FILE.exists()
    assert admin.post(ORDINARY["ngrok"], json={}).status_code == 200


# ── 操作紀錄 ─────────────────────────────────────────────────

def test_records_hold_nothing_sensitive(admin, fake, left, child, audits, caplog):
    state, code = tunnels.leftover_state(), next_code()
    fake.fail = tunnels.TunnelError("連不上")
    failed = _send(admin, code=code)
    assert failed.status_code == 500 and MAY_RUN in failed.json()["detail"]
    assert audits[-1]["status"] == 500 and audits[-1]["detail"][left] == 1  # 沒有成功的也要記下來
    fake.fail = None
    assert _send(admin).status_code == 200
    assert _send(admin, DISMISS_API).status_code == 200
    text = str(audits) + caplog.text
    for secret in (PASSWORD, code, state, "ngrok-token-value", "another-installation", tunnels.event_mode.installation()):
        assert secret not in text
    assert str(child.pid) not in str([entry["detail"] for entry in audits])
