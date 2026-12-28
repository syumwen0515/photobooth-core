"""通道異常後的恢復政策（RISK-06）：安全模式、限時活動模式、正常結束紀錄（app/tunnels.py、app/event_mode.py）。"""
import errno
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import (
    app_state, auth, backup, clear_data, cloudflared_manager, config, connection_settings, event_mode, leftover_process, main,
    ngrok_manager, restore_flow, tunnels,
)
from app.routes import reset
from mfa_helpers import next_code, operator_session, run_python
from race_helpers import Gate, interrupt
from test_tunnel_records import _break_everything, _break_folder, _no_revoked_note, restart_service_without_saving as crash  # noqa: F401
from test_tunnels import CF_API, NGROK_API, STATUS, admin, audits, clock, fake, restart_service, state_file, write_state  # noqa: F401

# ruff: noqa: F811
EVENT_API, NOTICE_API = config.API_ADMIN_TUNNEL_EVENT_ROUTE, config.API_ADMIN_TUNNEL_NOTICE_ROUTE
HOUR = 3600
PASSWORD = "operator-password"


@pytest.fixture(autouse=True)
def _no_notice():
    yield
    (config.MFA_SECRETS_DIR / config.TUNNEL_POLICY_NOTICE_FILE_NAME).unlink(missing_ok=True)
    config.TUNNEL_PROCESS_FILE.unlink(missing_ok=True)


@pytest.fixture
def running(fake, clock):
    tunnels.start("ngrok", 8000, None)
    return fake


@pytest.fixture
def event(running):
    tunnels.open_event_mode(480)
    return running


def record():
    return json.loads(state_file().read_text(encoding="utf-8"))


def later(clock, seconds):
    clock.value += seconds
    clock.wall += seconds


def recovered(fake):
    """服務重新啟動之後的第一次檢查。"""
    before = len(fake.starts)
    tunnels.check()
    return fake.running["ngrok"] and len(fake.starts) == before + 1


def reasons(audits, action):
    return [entry["detail"]["reason"] for entry in audits if entry["action"] == action]


# ── 安全模式：正常結束與異常結束 ─────────────────────────────

def test_safe_mode_is_the_default_and_a_crash_does_not_reopen_the_tunnel(running, audits):
    assert tunnels.status()["mode"] == "safe"
    crash(running)
    status = tunnels.status()
    assert (status["state"], status["blocked"], status["auto_recover"]) == ("unapproved", "crashed", False)
    assert not recovered(running)
    assert reasons(audits, "沒有自動恢復對外通道") == ["上次沒有正常結束，安全模式不自動恢復"]
    restart_service(running)  # 之後正常重開，也不能變成可以恢復
    assert not recovered(running) and tunnels.status()["blocked"] == "crashed"
    tunnels.start("ngrok", 8000, None)
    restart_service(running)
    assert recovered(running)


def test_clean_shutdown_is_used_once(running):
    tunnels.shutdown()
    assert record()["closed"]
    tunnels.load()
    assert record()["closed"] is None  # 還沒恢復之前就已經註銷
    crash(running)
    assert not recovered(running) and tunnels.status()["blocked"] == "crashed"


def test_clean_shutdown_that_cannot_be_cleared_is_not_used_again(running, monkeypatch):
    """註銷失敗但備用位置寫得進去：這次等磁碟正常再恢復；這次若當掉，下次不可再拿它當依據。"""
    tunnels.shutdown()
    kept = state_file().read_bytes()
    with monkeypatch.context() as patch:
        _break_folder(patch, errno.EROFS)
        tunnels.load()
        assert not recovered(running) and tunnels.status()["state"] == "retrying"
        crash(running)
        assert state_file().read_bytes() == kept
        assert tunnels.status()["blocked"] == "crashed"
    crash(running)
    assert not recovered(running) and tunnels.status()["blocked"] == "crashed"


def test_clean_shutdown_that_cannot_be_cleared_anywhere_is_refused(running, monkeypatch, audits):
    tunnels.shutdown()
    with monkeypatch.context() as patch:
        _break_everything(patch)
        tunnels.load()
        assert tunnels.status()["blocked"] == "reused" and not recovered(running)
    tunnels.check()  # 磁碟恢復後把「已經結束」補寫進去
    assert record()["approval"] is None and record()["ended"] == "reused"
    assert reasons(audits, "沒有自動恢復對外通道") == ["無法註銷上次正常結束的紀錄"]


def test_clean_shutdown_after_an_unrecovered_crash_gives_no_right_to_recover(event, clock):
    """活動模式期間當掉、還沒恢復成功就正常關閉；重開時活動模式已經到期。"""
    event.fail = RuntimeError("no network")
    crash(event)
    tunnels.check()
    tunnels.shutdown()
    assert record()["closed"] is None
    later(clock, 9 * HOUR)
    event.fail = None
    tunnels.load()
    assert not recovered(event) and tunnels.status()["blocked"] == "crashed"


@pytest.mark.parametrize("value", [True, False])
def test_first_start_after_an_update_needs_admin(running, value, audits):
    """舊版的紀錄沒有註銷過，不能確定是這一次的正常結束。"""
    old = record()
    del old["event"]
    write_state(json.dumps({**old, "closed": value}))
    tunnels.load()
    status = tunnels.status()
    assert (status["mode"], status["blocked"], recovered(running)) == ("safe", "upgraded", False)
    assert reasons(audits, "沒有自動恢復對外通道") == ["更新版本後需要 admin 重新啟動一次"]


@pytest.mark.parametrize("value", ["", "x", "a" * 64, 1, [], {}, "鹽"])
def test_clean_record_that_does_not_match_is_a_crash(running, value):
    write_state(json.dumps({**record(), "closed": value}))
    tunnels.load()
    assert tunnels.status()["blocked"] == "crashed" and not recovered(running)


def test_dropped_tunnel_is_restarted_in_both_modes_while_the_service_runs(running, clock):
    for _ in range(2):
        running.running["ngrok"] = False
        tunnels.check()
        clock.value += tunnels.status()["retry_in"]
        assert recovered(running)
        tunnels.open_event_mode(480)


def test_stop_that_reached_no_disk_stays_stopped_in_safe_mode(running, monkeypatch):
    with monkeypatch.context() as patch:
        _break_everything(patch)
        with pytest.raises(tunnels.TunnelError, match="可能會再次啟動"):
            tunnels.stop("ngrok")
        crash(running)
    tunnels.load()
    assert not recovered(running)


# ── 活動模式：期限 ───────────────────────────────────────────

def test_event_mode_recovers_after_a_crash_until_it_expires(event, clock, audits):
    for _ in range(2):  # 可以不只一次
        later(clock, HOUR)
        crash(event)
        assert recovered(event)
    last = audits[-1]["detail"]
    assert (last["after"], last["mode"]) == (tunnels.CRASHED, "活動模式")
    later(clock, 6 * HOUR)
    assert tunnels.status()["mode"] == "safe"  # 還沒有定時檢查就已經不採用
    crash(event)
    assert not recovered(event)
    assert tunnels.status()["event_ended"] == "expired" and reasons(audits, "活動模式結束") == ["到期"]


@pytest.mark.parametrize("before_end, works", [(5, True), (0, False)])
def test_the_last_seconds_of_event_mode(event, clock, before_end, works):
    later(clock, 8 * HOUR - before_end)
    crash(event)
    assert recovered(event) is works


def test_expiry_leaves_the_running_tunnel_alone(event, clock, audits):
    later(clock, 8 * HOUR)
    tunnels.check()
    status = tunnels.status()
    assert (status["state"], status["mode"], status["auto_recover"]) == ("running", "safe", True)
    assert len(event.starts) == 1 and record()["event"] is None
    assert reasons(audits, "活動模式結束") == ["到期"]
    restart_service(event)  # 正常重開仍會恢復
    assert recovered(event)
    crash(event)
    assert not recovered(event)


@pytest.mark.parametrize("while_launching", [False, True])
def test_expiry_before_the_recovery_succeeds_cancels_it(event, clock, while_launching):
    crash(event)
    if while_launching:
        event.on_start = lambda: later(clock, 9 * HOUR)
    else:
        event.fail = RuntimeError("no network")
        tunnels.check()
        later(clock, 9 * HOUR)
        event.fail = None
    tunnels.check()
    assert not event.running["ngrok"] and tunnels.status()["blocked"] == "crashed"


def test_expiry_after_giving_up_ends_the_right_to_recover(event, clock):
    event.fail = RuntimeError("no network")
    crash(event)
    for _ in range(40):
        later(clock, 400)
        tunnels.check()
        if tunnels.status()["state"] == "failed":
            break
    assert tunnels.status()["state"] == "failed"
    later(clock, 9 * HOUR)
    tunnels.check()
    assert tunnels.status()["blocked"] == "crashed"


def test_ending_early_keeps_the_tunnel_and_stops_a_pending_recovery(event, clock):
    tunnels.end_event_mode()
    assert event.running["ngrok"] and tunnels.status()["mode"] == "safe" and record()["event"] is None
    tunnels.open_event_mode(240)
    crash(event)
    tunnels.end_event_mode()
    assert not recovered(event) and tunnels.status()["blocked"] == "crashed"


def test_extending_counts_from_now(event, clock):
    later(clock, 7 * HOUR)
    tunnels.check()
    assert tunnels.open_event_mode(config.TUNNEL_EVENT_MAX_MINUTES) is True
    status = tunnels.status()
    assert abs(status["event_remaining"] - 24 * HOUR) < 5
    assert abs(status["event_expires_at"] - (time.time() + clock.wall + 24 * HOUR)) < 5
    later(clock, 24 * HOUR)
    assert tunnels.status()["mode"] == "safe"


@pytest.mark.parametrize("how, reason", [("expired", "到期"), ("clock", "系統時間往回調"), ("ended", "提早結束")])
def test_event_mode_that_ends_during_the_recovery_leaves_nothing_behind(event, clock, audits, how, reason):
    crash(event)
    event.on_start = {
        "expired": lambda: later(clock, 9 * HOUR), "clock": lambda: setattr(clock, "wall", clock.wall - 600),
        "ended": tunnels.end_event_mode,
    }[how]
    for _ in range(3):  # 之後的檢查也不可以出錯
        tunnels.check()
    assert not event.running["ngrok"] and tunnels.status()["blocked"] == "crashed" and tunnels._event is None
    assert reasons(audits, "活動模式結束") == ([reason] if how != "ended" else [])


# ── 時間異常 ────────────────────────────────────────────────

def test_clock_set_back_does_not_give_more_time(event, clock):
    later(clock, 7 * HOUR)
    tunnels.check()
    clock.wall -= config.TUNNEL_EVENT_CLOCK_TOLERANCE_SECONDS - 5  # 一般校時
    assert tunnels.status()["mode"] == "event"
    clock.value += HOUR  # 系統時間慢了，仍照經過的時間到期
    assert tunnels.status()["mode"] == "safe"


@pytest.mark.parametrize("restarted", [False, True], ids=["running", "after-power-loss"])
def test_clock_set_back_ends_event_mode(event, clock, audits, restarted):
    later(clock, HOUR)
    tunnels.check()
    clock.wall -= 600
    if restarted:
        crash(event)
        assert not recovered(event)
    else:
        tunnels.check()
        assert event.running["ngrok"]
    assert tunnels.status()["mode"] == "safe" and reasons(audits, "活動模式結束") == ["系統時間往回調"]
    clock.wall += 600  # 調回來也要重新開啟
    tunnels.check()
    assert tunnels.status()["mode"] == "safe"


def test_clock_set_back_between_two_saves_is_noticed(event, clock):
    clock.value += 55
    clock.wall -= 35  # 過了 55 秒、往回調 90 秒：只比上次儲存的時間早 35 秒
    assert tunnels.status()["mode"] == "safe"


def test_clock_set_back_right_before_a_crash_gives_no_more_than_the_saved_time(event, clock):
    later(clock, 7 * HOUR + 55 * 60)
    tunnels.check()  # 還剩 5 分鐘
    clock.wall -= 50
    crash(event)
    assert tunnels.status()["event_remaining"] <= 5 * 60
    clock.value += 5 * 60
    tunnels.check()
    assert tunnels.status()["mode"] == "safe"


def test_clock_set_forward_ends_event_mode_early(event, clock):
    clock.wall += 9 * HOUR
    tunnels.check()
    clock.wall -= 9 * HOUR
    assert tunnels.status()["mode"] == "safe" and tunnels.status()["event_ended"] == "expired"


def test_last_confirmed_time_is_kept_on_disk(event, clock):
    first = record()["event"]["seen_at"]
    later(clock, config.TUNNEL_EVENT_REFRESH_SECONDS)
    tunnels.check()
    assert record()["event"]["seen_at"] >= first + config.TUNNEL_EVENT_REFRESH_SECONDS


# ── 授權紀錄遺失、損壞或寫不進去 ─────────────────────────────

def _changed(**changes):
    return lambda value: {**value, **changes}


DAMAGE = {
    "missing": lambda value: None,
    "wrong-type": lambda value: "event",
    "empty": lambda value: {},
    "longer": lambda value: {**value, "expires_at": value["expires_at"] + 1},
    "no-proof": _changed(proof=None),
    "other-proof": _changed(proof="0" * 64),
    "text-time": _changed(expires_at="9999999999"),
    "float-time": lambda value: {**value, "seen_at": float(value["seen_at"])},
    "bool-time": _changed(opened_at=True),
}


@pytest.mark.parametrize("damage", list(DAMAGE))
def test_damaged_event_record_means_safe_mode(event, damage):
    data = record()
    write_state(json.dumps({**data, "event": DAMAGE[damage](data["event"])}))
    crash(event)
    assert tunnels.status()["mode"] == "safe" and not recovered(event)
    assert tunnels.status()["event_ended"] == (None if damage == "missing" else "unconfirmed")


@pytest.mark.parametrize("opened, seen, expires", [(0, 0, 25 * HOUR), (0, -10, HOUR), (0, 2 * HOUR, HOUR), (HOUR, HOUR, 0)])
def test_times_that_make_no_sense_are_refused_even_with_a_valid_proof(event, opened, seen, expires):
    approval, now = record()["approval"], int(time.time())
    made_up = event_mode.Event(now + opened, now + expires, now + seen, HOUR, event_mode.place())
    assert event_mode.read(event_mode.record(made_up, approval), approval, now) == (None, "unconfirmed")


def test_event_record_of_another_approval_is_refused(event):
    old = record()["event"]
    tunnels.stop("ngrok")
    tunnels.start("ngrok", 8000, None)
    write_state(json.dumps({**record(), "event": old}))
    crash(event)
    assert not recovered(event) and tunnels.status()["event_ended"] == "unconfirmed"


@pytest.mark.parametrize("break_disk", [_break_folder, _break_everything])
def test_event_mode_that_cannot_be_recorded_is_not_on(running, monkeypatch, audits, break_disk):
    with monkeypatch.context() as patch:
        break_disk(patch)
        with pytest.raises(tunnels.TunnelError, match="現在是安全模式"):
            tunnels.open_event_mode(480)
        status = tunnels.status()
        assert (status["mode"], status["event_unavailable"], status["state"]) == ("safe", "unsaved", "running")
        with pytest.raises(tunnels.TunnelError) as error:
            tunnels.open_event_mode(480)
        assert error.value.status == 409
    crash(running)
    assert not recovered(running)
    assert reasons(audits, "活動模式結束") == ["授權紀錄無法寫入磁碟"]


def test_event_mode_ends_when_the_disk_stays_unwritable(event, clock, monkeypatch):
    with monkeypatch.context() as patch:
        _break_folder(patch)
        later(clock, config.TUNNEL_EVENT_REFRESH_SECONDS)
        tunnels.check()
        assert tunnels.status()["mode"] == "event"  # 短暫失敗不影響活動
        later(clock, config.TUNNEL_EVENT_WRITE_GRACE_SECONDS)
        tunnels.check()
        assert tunnels.status()["mode"] == "safe" and tunnels.status()["event_ended"] == "unsaved"
        assert event.running["ngrok"]
    tunnels.check()
    assert record()["event"] is None


def test_early_end_that_cannot_be_recorded_says_so(event, monkeypatch):
    with monkeypatch.context() as patch:
        _break_everything(patch)
        with pytest.raises(tunnels.TunnelError, match="仍可能依原本的期限自動恢復"):
            tunnels.end_event_mode()
        assert tunnels.status()["mode"] == "safe" and tunnels.status()["unsaved"]
    tunnels.check()
    assert record()["event"] is None


@pytest.mark.parametrize("how", ["ended", "clock"])
def test_end_that_reaches_only_the_backup_place_is_kept_after_a_crash(event, clock, monkeypatch, how):
    with monkeypatch.context() as patch:
        _break_folder(patch)
        if how == "ended":
            tunnels.end_event_mode()  # 已經確實記下來，不必警告
        else:
            clock.wall -= config.TUNNEL_EVENT_CLOCK_TOLERANCE_SECONDS + 1
            tunnels.check()
            clock.wall += config.TUNNEL_EVENT_CLOCK_TOLERANCE_SECONDS + 1  # 時間改回來之後，紀錄看起來又有效
        assert tunnels.status()["mode"] == "safe"
    assert record()["event"]  # 磁碟上還是舊的活動授權
    crash(event)
    assert not recovered(event) and tunnels.status()["blocked"] == "crashed"


def test_clean_record_is_not_used_when_only_the_end_of_event_mode_was_noted(event, clock, monkeypatch):
    """活動模式在服務關閉期間到期，啟動時磁碟又寫不進去：正常結束的紀錄同樣只能用這一次。"""
    tunnels.shutdown()
    later(clock, 9 * HOUR)
    with monkeypatch.context() as patch:
        _break_folder(patch)
        tunnels.load()
        assert tunnels.status()["state"] == "retrying"
    assert record()["closed"] and record()["event"]
    crash(event)
    assert not recovered(event) and tunnels.status()["blocked"] == "crashed"


def test_event_mode_can_be_opened_again_after_an_end_that_was_only_noted(event, monkeypatch):
    with monkeypatch.context() as patch:
        _break_folder(patch)
        tunnels.end_event_mode()
    tunnels.check()
    assert not config.TUNNEL_REVOKED_FILE.exists()
    tunnels.open_event_mode(60)
    crash(event)
    assert recovered(event)


@pytest.mark.parametrize("mode", ["safe", "event"])
@pytest.mark.parametrize("unreadable", ["note", "record"])
def test_record_that_could_not_be_confirmed_once_is_never_used_later(running, monkeypatch, mode, unreadable):
    """啟動時暫時讀不到紀錄，當次不恢復；之後當掉再啟動時又讀得到，也不能採用那份舊的紀錄。"""
    if mode == "event":
        tunnels.open_event_mode(60)
    tunnels.shutdown()

    def fail(*_args):
        raise OSError(errno.EIO, "測試")

    with monkeypatch.context() as patch:
        if unreadable == "note":
            patch.setattr(tunnels, "_ended_elsewhere", lambda _salt: "unconfirmed")
        else:
            patch.setattr(tunnels.private_dir, "read_file", fail)
        tunnels.load()
        assert tunnels.status()["blocked"] == ("unconfirmed" if unreadable == "note" else "unreadable")
    for _ in range(2):
        crash(running)
        assert not recovered(running) and tunnels.status()["blocked"] == "unconfirmed"
    tunnels.start("ngrok", 8000, None)  # admin 重新啟動後恢復正常
    tunnels.shutdown()
    tunnels.load()
    assert recovered(running)


@pytest.mark.parametrize("noted", ["event", "clean", "stopped"])
def test_note_that_is_no_longer_visible_gives_no_right_to_recover(event, monkeypatch, tmp_path, noted):
    """「已經結束」只記在日誌資料夾，之後換了 LOG_DIR：看不到註記時，舊的紀錄也不能採用。"""
    if noted == "clean":
        tunnels.shutdown()
    with monkeypatch.context() as patch:
        _break_folder(patch)
        if noted == "event":
            tunnels.end_event_mode()
        elif noted == "clean":
            tunnels.load()
        else:
            with pytest.raises(tunnels.TunnelError):
                tunnels.stop("ngrok")
    assert config.TUNNEL_REVOKED_FILE.exists() and record()["event"]
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(config, "TUNNEL_REVOKED_FILE", tmp_path / "logs" / config.TUNNEL_REVOKED_FILE.name)
    crash(event)
    assert not recovered(event) and tunnels.status()["blocked"] == "crashed"


def test_end_is_kept_when_the_disk_may_hold_the_old_or_the_new_approval(event, monkeypatch):
    """寫入新授權時只有最後一步失敗：磁碟上可能是新的或舊的，兩個都帶有活動模式。"""
    old = state_file().read_bytes()
    replace = tunnels.private_dir.replace_file
    with monkeypatch.context() as patch:
        _break_folder(patch)

        def last_step_fails(*arguments):
            replace(*arguments)
            raise tunnels.private_dir.PrivateDirError("同步失敗")

        patch.setattr(tunnels.private_dir, "replace_file", last_step_fails)
        tunnels.start("ngrok", 8000, None)
        new = state_file().read_bytes()
        assert old != new and tunnels.status()["mode"] == "event"
        _break_folder(patch)
        tunnels.end_event_mode()
        note = config.TUNNEL_REVOKED_FILE.read_bytes()
    for content in (old, new):
        config.TUNNEL_REVOKED_FILE.write_bytes(note)
        write_state(content.decode("utf-8"))
        crash(event)
        assert not recovered(event) and tunnels.status()["mode"] == "safe"


# ── 手動停止、設定變更 ───────────────────────────────────────

def test_manual_stop_wins_over_event_mode(event, audits):
    tunnels.stop("ngrok")
    assert not state_file().exists() and tunnels.status()["mode"] == "safe"
    assert reasons(audits, "活動模式結束") == ["停止通道"]
    crash(event)
    assert not recovered(event) and tunnels.status()["state"] == "stopped"
    tunnels.start("ngrok", 8000, None)  # 重新啟動不會帶回活動模式
    assert tunnels.status()["mode"] == "safe"
    crash(event)
    assert not recovered(event)


def test_manual_stop_that_reaches_only_the_backup_place_wins_over_event_mode(event, monkeypatch):
    with monkeypatch.context() as patch:
        _break_folder(patch)
        with pytest.raises(tunnels.TunnelError, match="重開後不會自動啟動"):
            tunnels.stop("ngrok")
    assert record()["event"]  # 磁碟上還是舊的活動授權
    crash(event)
    assert not recovered(event) and tunnels.status()["state"] == "stopped"


def test_system_reset_ends_event_mode(event):
    tunnels.forget("ngrok")
    assert not state_file().exists() and tunnels.status()["mode"] == "safe"


@pytest.mark.parametrize("change", ["token", "policy", "access"])
def test_changed_settings_end_event_mode_for_good(event, monkeypatch, audits, change):
    real = app_state.setting
    if change == "token":
        connection_settings.save_ngrok_token("another-token-value")
    elif change == "policy":
        config.NGROK_TRAFFIC_POLICY_FILE.write_text("on_http_request: []\n", encoding="utf-8")
    else:
        monkeypatch.setattr(app_state, "setting", lambda key: ("10.0.0.0/8",) if key == "admin_allowed_networks" else real(key))
    tunnels.settings_saved()
    assert tunnels.status()["mode"] == "safe" and event.running["ngrok"]
    assert reasons(audits, "活動模式結束") == ["設定改變"]
    connection_settings.save_ngrok_token("ngrok-token-value")
    config.NGROK_TRAFFIC_POLICY_FILE.unlink(missing_ok=True)
    monkeypatch.setattr(app_state, "setting", real)
    tunnels.settings_saved()
    tunnels.start("ngrok", 8000, None)  # admin 重新確認後是安全模式
    assert tunnels.status()["mode"] == "safe"
    crash(event)
    assert not recovered(event)


def test_settings_changed_while_the_service_was_off(event):
    connection_settings.save_ngrok_token("another-token-value")
    crash(event)
    assert not recovered(event)
    assert tunnels.status()["blocked"] == "settings" and tunnels.status()["mode"] == "safe"


def test_retrying_by_hand_with_the_same_settings_keeps_the_end_time(event, clock):
    before = tunnels.status()["event_expires_at"]
    event.running["ngrok"] = False
    later(clock, HOUR)
    tunnels.start("ngrok", 8000, None)
    assert (tunnels.status()["mode"], tunnels.status()["event_expires_at"]) == ("event", before)
    crash(event)
    assert recovered(event)


def test_start_with_another_connection_ends_event_mode(event):
    event.running["ngrok"] = False
    tunnels.start("cloudflare", 8000, None)
    assert tunnels.status()["mode"] == "safe" and tunnels.status()["event_ended"] == "restarted"


# ── 備份還原與主機搬移 ───────────────────────────────────────

def test_event_mode_is_not_in_a_backup():
    assert not (config.MFA_SECRETS_DIR / config.TUNNEL_STATE_FILE_NAME).is_relative_to(config.STORAGE_DIR)


def test_restore_in_the_admin_page_ends_event_mode(event, monkeypatch, audits):
    monkeypatch.setattr(auth, "init", lambda _path: None)
    monkeypatch.setattr(connection_settings, "reload_line_bot", lambda: False)
    restore_flow._reload_state_after_restore()
    assert event.running["ngrok"] and tunnels.status()["mode"] == "safe" and record()["event"] is None
    assert reasons(audits, "活動模式結束") == ["還原備份"]
    crash(event)
    assert not recovered(event)


# ── 自動恢復進行中，服務關閉或開始還原 ──────────────────────

@pytest.mark.parametrize("where", ["comparing", "checking", "launching", "recording"])
@pytest.mark.parametrize("what", ["shutdown", "restore"])
def test_shutdown_or_restore_during_a_recovery_wins(event, clock, monkeypatch, where, what):
    crash(event)
    if where == "comparing":
        gate = Gate(monkeypatch, tunnels, "_still_approved")
    elif where == "checking":
        gate = Gate(monkeypatch, tunnels, "_unsafe_reason")
    elif where == "launching":
        gate = Gate(monkeypatch, tunnels.ngrok_manager, "start_tunnel")
    else:
        gate = Gate(monkeypatch, tunnels, "_still_approved", 3)  # 檢查開始、啟動之前、啟動之後
    interrupt(gate, tunnels.check, tunnels.shutdown if what == "shutdown" else tunnels.prepare_restore)
    assert not event.running["ngrok"]
    if what == "restore":
        assert tunnels.status()["mode"] == "safe" and record()["event"] is None
        tunnels.check()
        assert not event.running["ngrok"] and tunnels.status()["blocked"] == "crashed"  # 這次是當掉之後的恢復
    else:
        starts = len(event.starts)
        later(clock, 60)
        tunnels.check()  # 服務已經關閉：背景工作最後一輪不可再啟動
        assert len(event.starts) == starts


def test_restore_in_the_admin_page_is_refused_when_event_mode_stays_on_disk(event, archive, monkeypatch):
    storage, path = archive
    with monkeypatch.context() as patch:
        _break_folder(patch)
        with pytest.raises(ValueError, match="沒有還原"):
            backup.restore_backup(path, storage, end_event_mode=tunnels.prepare_restore)
    assert not backup.list_pre_restore_dirs(storage)
    backup.restore_backup(path, storage, end_event_mode=tunnels.prepare_restore)
    assert event.running["ngrok"] and record()["event"] is None


@pytest.fixture
def archive(tmp_path):
    storage = tmp_path / "other" / "storage"
    storage.mkdir(parents=True)
    (storage / "index_text.json").write_text("{}", encoding="utf-8")
    return storage, backup.create_backup(tmp_path / "backup.zip", storage)


def test_restore_from_the_command_line_ends_event_mode(event, archive):
    """服務停止後還原：記憶體裡沒有活動模式可以結束，要從磁碟上的紀錄拿掉。"""
    storage, path = archive
    backup.restore_backup(path, storage)
    assert record()["event"] is None and record()["approval"]
    crash(event)
    assert not recovered(event) and tunnels.status()["blocked"] == "crashed"


def test_restore_is_refused_when_event_mode_cannot_be_ended(event, archive, monkeypatch):
    storage, path = archive
    with monkeypatch.context() as patch:
        _break_folder(patch)
        with pytest.raises(ValueError, match="沒有還原"):
            backup.restore_backup(path, storage)
    assert record()["event"]
    assert not backup.list_pre_restore_dirs(storage)


@pytest.mark.parametrize("content", [None, b"{", b"[]", b"null", b'{"provider": null}'])
def test_restore_ignores_a_record_that_would_not_be_used_anyway(fake, archive, content):
    storage, path = archive
    if content is not None:
        write_state(content.decode())
    backup.restore_backup(path, storage)
    assert (state_file().read_bytes() if state_file().exists() else None) == content


def _another_machine(monkeypatch, _tmp_path):
    monkeypatch.setattr(event_mode, "_machine_id", lambda: "another-machine")


def _unknown_machine(monkeypatch, _tmp_path):
    monkeypatch.setattr(event_mode, "_machine_id", lambda: None)


def _copied_secrets(monkeypatch, tmp_path):
    copy = tmp_path / "copied-secrets"
    shutil.copytree(config.MFA_SECRETS_DIR, copy)
    copy.chmod(0o700)
    real = event_mode._folder
    # 複製到另一台後放在相同的路徑：路徑一樣，資料夾編號不同
    monkeypatch.setattr(event_mode, "_folder", lambda path: [real(path)[0], real(copy)[1]] if path == config.MFA_SECRETS_DIR else real(path))


@pytest.mark.parametrize("closed_normally", [False, True])
@pytest.mark.parametrize("move", [_another_machine, _unknown_machine, _copied_secrets])
def test_records_moved_to_another_host_are_not_used(event, monkeypatch, tmp_path, move, closed_normally):
    if closed_normally:
        tunnels.shutdown()
    move(monkeypatch, tmp_path)
    crash(event)
    assert not recovered(event) and tunnels.status()["mode"] == "safe" and tunnels.status()["blocked"] == "crashed"


def test_replaced_storage_folder_ends_event_mode_only(event, monkeypatch, tmp_path):
    tunnels.shutdown()
    monkeypatch.setattr(config, "STORAGE_DIR", tmp_path)
    tunnels.load()
    assert tunnels.status()["mode"] == "safe" and recovered(event)  # 正常結束仍可以恢復


def test_event_mode_needs_an_identifiable_host(running, monkeypatch):
    monkeypatch.setattr(event_mode, "_machine_id", lambda: None)
    assert tunnels.status()["event_unavailable"] == "host"
    with pytest.raises(tunnels.TunnelError, match="無法辨識這台主機"):
        tunnels.open_event_mode(480)


_real_machine_id = event_mode._machine_id


def test_this_machine_has_a_stable_id():
    """Windows 讀登錄檔、Linux 讀 machine-id；CI 兩種系統都會執行。"""
    if os.name != "nt" and not any(path.exists() for path in event_mode._MACHINE_ID_FILES):
        pytest.skip("這個 Linux 環境沒有 machine-id")
    assert _real_machine_id() and _real_machine_id() == _real_machine_id()
    assert event_mode.host() == event_mode.host() and event_mode.place() != event_mode.host()


@pytest.mark.skipif(os.name == "nt", reason="Windows 不讀這個檔案")
@pytest.mark.parametrize("content", ["", "uninitialized\n", "x" * 32])
def test_unusable_machine_id_is_not_an_identity(tmp_path, monkeypatch, content):
    file = tmp_path / "machine-id"
    file.write_text(content, encoding="utf-8")
    monkeypatch.setattr(event_mode, "_MACHINE_ID_FILES", (tmp_path / "missing", file))
    assert _real_machine_id() is None


# ── 真正的程序：正常結束、強制結束 ───────────────────────────

_SERVICE = """
import sys
from app import cloudflared_manager, config, connection_settings, leftover_process, main, master_key, ngrok_manager, tunnels
running = []
ngrok_manager.is_active = ngrok_manager.is_connected = lambda: bool(running)
ngrok_manager.start_tunnel = lambda *_a: running.append(1) or 'https://a.example.com'
ngrok_manager.stop_tunnel = running.clear
ngrok_manager.get_tunnel_url = lambda: None
leftover_process.identify = lambda pid: {"pid": 2**30, "started": "earlier"}
tunnels._unsafe_reason = lambda port: None
config.create_storage_dirs()
master_key.prepare()
tunnels.load()
if 'start' in sys.argv:
    connection_settings.save_ngrok_token('ngrok-token-value')
    tunnels.start('ngrok', 8000, None)
if 'event' in sys.argv:
    tunnels.open_event_mode(30)
tunnels.check()
print('up' if running else 'down', tunnels.status()['mode'], tunnels.status()['blocked'], flush=True)
if input() == 'close':
    tunnels.shutdown()
"""


@pytest.mark.parametrize("mode, end, expected", [
    ("safe", "kill", "down safe crashed"), ("safe", "close", "up safe None"),
    ("event", "kill", "up event None"), ("event", "close", "up event None"),
])
def test_real_process_that_is_killed_or_closed(tmp_path, mode, end, expected):
    if _real_machine_id() is None:
        pytest.skip("這個環境沒有主機識別碼")
    env = {**os.environ, "PB_TEST_STORAGE_DIR": str(tmp_path / "storage"), "LOG_DIR": str(tmp_path / "logs"),
           "MFA_SECRETS_DIR": str(tmp_path / "secrets")}

    def service(*arguments):
        return run_python(f"import sys; sys.argv = {['uvicorn', *arguments]!r}\n{_SERVICE}", env)

    first = service("start", *(["event"] if mode == "event" else []))
    line = first.stdout.readline().strip()
    assert line.startswith("up "), first.communicate(timeout=60)[1]
    if end == "kill":
        first.kill()
        first.communicate(timeout=60)
    else:
        first.communicate("close\n", timeout=60)
    second = service()
    line = second.stdout.readline().strip()
    second.kill()
    assert line == expected, second.communicate(timeout=60)[1]


# ── 服務當掉後還在執行的通道程序 ────────────────────────────

@pytest.fixture
def child():
    process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    yield process
    process.kill()
    process.communicate()


def test_leftover_tunnel_is_ended_before_deciding_anything(fake, clock, monkeypatch, audits, child):
    """安全模式不恢復，也不能讓上次的程序繼續對外開放。"""
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    assert record()["process"]["pid"] == child.pid
    crash(fake)
    assert child.wait(timeout=10) is not None
    assert tunnels.status()["blocked"] == "crashed" and tunnels.status()["leftover"] is False
    assert [entry["action"] for entry in audits] == ["結束上次留下的通道程序", "沒有自動恢復對外通道"]


def test_another_program_with_the_same_number_is_not_touched(fake, clock, monkeypatch, child):
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    data = record()
    for known in ({**data["process"], "started": "earlier"}, {"pid": child.pid}, {"pid": "1", "started": "x"}, {"pid": -1, "started": "x"}, [], 7):
        write_state(json.dumps({**data, "process": known}))
        tunnels.load()
    assert child.poll() is None


def test_leftover_that_cannot_be_ended_is_reported(running, monkeypatch, audits):
    monkeypatch.setattr(leftover_process, "end", lambda _known: leftover_process.FAILED)
    write_state(json.dumps({**record(), "process": {**record()["process"], "pid": 12345}}))
    crash(running)
    assert tunnels.status()["leftover"] is True
    assert (audits[0]["action"], audits[0]["status"]) == ("結束上次留下的通道程序", 500)


def test_ended_process_has_no_identity(child):
    known = leftover_process.identify(child.pid)
    assert known and known == leftover_process.identify(child.pid)
    child.kill()
    child.wait()
    assert leftover_process.identify(child.pid)["started"] is None
    assert leftover_process.is_gone(known) and leftover_process.end(known) == leftover_process.GONE


def test_process_that_cannot_be_checked_is_never_taken_as_gone(child, monkeypatch):
    known = leftover_process.identify(child.pid)

    def denied(*_args):
        raise PermissionError("測試")

    monkeypatch.setattr(leftover_process, "_started", denied)
    if os.name == "nt":
        monkeypatch.setattr(leftover_process, "_open", denied)
    assert leftover_process.identify(child.pid) == {"pid": child.pid, "started": None}
    assert not leftover_process.is_gone(known) and leftover_process.end(known) == leftover_process.UNKNOWN
    for damaged in ({}, [], 7, {"pid": child.pid, "started": None}, {"pid": None, "started": None}):
        assert leftover_process.end(damaged) == leftover_process.UNKNOWN and not leftover_process.is_gone(damaged)
    assert child.poll() is None and leftover_process.end(None) == leftover_process.GONE


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux 的 pidfd")
def test_number_reused_during_the_check_is_not_touched(child, monkeypatch):
    """核對之前原本的程序已經結束，編號換成別的程式：只核對、不送出訊號。"""
    known = leftover_process.identify(child.pid)
    monkeypatch.setattr(leftover_process, "_started", lambda _pid: "another")
    monkeypatch.setattr(leftover_process.signal, "pidfd_send_signal", lambda *_a: pytest.fail("送出了訊號"))
    assert leftover_process.end(known) == leftover_process.GONE and child.poll() is None


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="Linux 的 pidfd")
def test_old_kernel_leaves_the_process_to_admin(child, monkeypatch):
    known = leftover_process.identify(child.pid)

    def unsupported(_pid):
        raise OSError(errno.ENOSYS, "測試")

    monkeypatch.setattr(leftover_process.os, "pidfd_open", unsupported)
    assert leftover_process.end(known) == leftover_process.FAILED and child.poll() is None


@pytest.mark.parametrize("result", [leftover_process.FAILED, leftover_process.UNKNOWN])
def test_no_second_tunnel_while_the_old_process_may_still_run(event, monkeypatch, result):
    """活動模式也一樣：先由 admin 確認，記錄留著，下次啟動再試。"""
    known = record()["process"]
    with monkeypatch.context() as patch:
        patch.setattr(leftover_process, "end", lambda one: result if one else leftover_process.GONE)
        patch.setattr(leftover_process, "is_gone", lambda _one: False)
        for _ in range(2):
            crash(event)
            assert not recovered(event)
            status = tunnels.status()
            assert status["leftover"] is True and status["blocked"] == "leftover" and record()["leftovers"] == [known]
    tunnels.check()  # 在主機上結束之後警告消失，但仍要由 admin 啟動
    assert tunnels.status()["leftover"] is False and not event.running["ngrok"] and record()["leftovers"] == []


def test_unidentified_process_warns_until_admin_dismisses_it(running, monkeypatch):
    monkeypatch.setattr(leftover_process, "identify", lambda pid: {"pid": pid, "started": None})
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:  # 管理程式確認程序已經結束
        patch.setattr(tunnels.ngrok_manager, "stop_tunnel", lambda: running.stop("ngrok") is None)
        tunnels.stop("ngrok")
    assert not state_file().exists() and tunnels.status()["leftover"] is False
    tunnels.start("ngrok", 8000, None)
    crash(running)
    assert tunnels.status()["leftover"] is True
    with pytest.raises(tunnels.TunnelError, match="例外啟動"):  # 一般啟動不算同意，警告也不會默默消失
        tunnels.start("ngrok", 8000, None)
    tunnels.start("ngrok", 8000, None, tunnels.leftover_state())
    assert tunnels.status()["leftover"] is True
    tunnels.dismiss_leftovers(tunnels.leftover_state(), None)
    assert tunnels.status()["leftover"] is False


def test_unidentified_process_that_is_not_confirmed_gone_is_not_called_stopped(event, clock, monkeypatch):
    """認不出程序，管理程式也沒有確認它結束：停止要回報失敗，警告留著，也不會自動恢復。"""
    monkeypatch.setattr(leftover_process, "identify", lambda pid: {"pid": pid, "started": None})
    tunnels.start("ngrok", 8000, None)
    event.running["ngrok"] = False  # 執行中斷線：恢復前也確認不了舊的程序
    tunnels.check()
    later(clock, 400)
    starts = len(event.starts)
    tunnels.check()
    assert len(event.starts) == starts and tunnels.status()["leftover"] is True
    with pytest.raises(tunnels.TunnelError):
        tunnels.stop("ngrok")
    assert tunnels.status()["leftover"] is True and record()["approval"] is None
    crash(event)
    assert not recovered(event) and tunnels.status()["leftover"] is True


@pytest.mark.parametrize("kills", [True, False])
def test_ngrok_stop_says_whether_the_process_is_gone(monkeypatch, child, kills):
    from pyngrok import ngrok, process

    monkeypatch.setattr(process, "_current_processes", {"ngrok": SimpleNamespace(proc=child)})
    monkeypatch.setattr(ngrok, "kill", child.kill if kills else lambda: None)
    monkeypatch.setattr(ngrok_manager, "_tunnel", None)
    monkeypatch.setattr(ngrok_manager, "_STOP_WAIT_SECONDS", 10 if kills else 0.1)
    assert ngrok_manager.stop_tunnel() is kills


def test_cloudflared_stop_says_whether_the_process_is_gone(monkeypatch, child):
    monkeypatch.setattr(cloudflared_manager, "_proc", child)
    monkeypatch.setattr(cloudflared_manager, "STOP_TIMEOUT_SECONDS", 0.1)
    with monkeypatch.context() as patch:
        patch.setattr(child, "terminate", lambda: None)
        patch.setattr(child, "kill", lambda: None)
        assert cloudflared_manager.stop() is False
    monkeypatch.setattr(cloudflared_manager, "STOP_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(cloudflared_manager, "_proc", child)
    assert cloudflared_manager.stop() is True and cloudflared_manager.stop() is False


# ── 剛啟動就被拒絕的通道，與進行中的恢復 ──────────────────────

def _refused_recovery(event, clock, monkeypatch, how):
    if how == "revoked":
        def refuse(_permit, action):
            if action.__name__ == "remember":
                raise tunnels.TunnelError("授權已經失效", 403)
            action()

        monkeypatch.setattr(tunnels.auth, "commit", refuse)
        with pytest.raises(tunnels.TunnelError):
            tunnels.start("ngrok", 8000, None)
        return
    event.on_start = {
        "expired": lambda: later(clock, 9 * HOUR), "ended": tunnels.end_event_mode,
        "settings": lambda: connection_settings.save_ngrok_token("another-token-value"),
    }[how]
    tunnels.check()


@pytest.mark.parametrize("stops", [True, False])
@pytest.mark.parametrize("how", ["expired", "ended", "settings", "revoked"])
def test_refused_launch_leaves_no_unnoticed_process(event, clock, monkeypatch, child, how, stops):
    """管理程式沒有停掉剛啟動的程序時，直接結束它；仍然結束不了就要留下紀錄與警告。"""
    crash(event)
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    if not stops:
        monkeypatch.setattr(leftover_process, "end", lambda one: leftover_process.FAILED if one else leftover_process.GONE)
    _refused_recovery(event, clock, monkeypatch, how)
    if stops:
        assert child.wait(timeout=10) is not None and tunnels.status()["leftover"] is False
    else:
        assert tunnels.status()["leftover"] is True and record()["leftovers"][0]["pid"] == child.pid


@pytest.mark.parametrize("admin", ["start", "stop"])
def test_recovery_does_not_touch_what_admin_did_just_before_it(event, clock, monkeypatch, admin):
    """檢查決定要恢復之後、取得操作權之前，admin 自己啟動或停止了：不可關掉或另外啟動通道。"""
    crash(event)
    begin, done = tunnels._begin, []

    def admin_first(operation, provider):
        if not done:
            done.append(True)
            tunnels.start("ngrok", 8000, None) if admin == "start" else tunnels.stop("ngrok")
            stopped.clear()
        begin(operation, provider)

    stopped, stop = [], tunnels._stop_process
    monkeypatch.setattr(tunnels, "_stop_process", lambda provider: stopped.append(provider) or stop(provider))
    monkeypatch.setattr(tunnels, "_begin", admin_first)
    starts = len(event.starts)
    tunnels.check()
    assert done and not stopped and tunnels._attempts == 0
    assert event.running["ngrok"] is (admin == "start") and len(event.starts) == starts + (admin == "start")


@pytest.mark.parametrize("how", ["stop", "reset"])
def test_crash_between_stop_and_the_end_of_the_process(event, monkeypatch, child, how):
    """按下停止、程序還沒結束時服務當掉：重開後要結束那個程序，而且維持停止。"""
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)

    def power_loss(_provider):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(tunnels, "_stop_process", power_loss)
        with pytest.raises(KeyboardInterrupt):
            tunnels.stop("ngrok") if how == "stop" else tunnels.forget("ngrok")
    data = record()
    assert (data["approval"], data["event"], data["closed"], data["ended"]) == (None, None, None, "stopped")
    assert data["process"]["pid"] == child.pid
    crash(event)
    assert child.wait(timeout=10) is not None
    assert tunnels.status()["state"] == "stopped" and not state_file().exists() and not recovered(event)


def test_stop_keeps_the_record_until_the_process_is_gone(running, monkeypatch, child):
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        patch.setattr(leftover_process, "end", lambda one: leftover_process.FAILED if one else leftover_process.GONE)
        for _ in range(2):  # 再按一次也不能說成功
            with pytest.raises(tunnels.TunnelError, match="無法確認 ngrok 已經停止"):
                tunnels.stop("ngrok")
        assert tunnels.status()["leftover"] is True and record()["leftovers"][0]["pid"] == child.pid
        assert record()["approval"] is None
        crash(running)
        assert tunnels.status()["leftover"] is True and tunnels.status()["state"] == "unconfirmed"
    crash(running)
    assert child.wait(timeout=10) is not None and not state_file().exists()


def _disk_full_after_the_launch(patch, fake, broken):
    """啟動前寫得進去，通道啟動之後才開始失敗。"""
    fake.on_start = lambda: broken(patch, errno.ENOSPC)


@pytest.mark.parametrize("how", ["start", "recover"])
def test_process_is_found_after_a_crash_when_only_the_backup_place_works(event, clock, monkeypatch, child, how):
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    if how == "recover":
        crash(event)
    else:
        tunnels.stop("ngrok")
    with monkeypatch.context() as patch:
        _disk_full_after_the_launch(patch, event, _break_folder)
        tunnels.check() if how == "recover" else tunnels.start("ngrok", 8000, None)
        assert event.running["ngrok"] and tunnels.status()["unsaved"] and config.TUNNEL_PROCESS_FILE.exists()
    event.on_start = None
    crash(event)
    assert child.wait(timeout=10) is not None and tunnels.status()["leftover"] is False
    if how == "start":
        assert not recovered(event)
    tunnels.save()
    assert not config.TUNNEL_PROCESS_FILE.exists()


@pytest.mark.parametrize("how", ["start", "recover"])
def test_tunnel_whose_process_cannot_be_recorded_is_stopped(event, clock, monkeypatch, child, audits, how):
    """兩個位置都記不下程序：服務當掉後找不到它，所以不能讓它繼續對外開放。"""
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    if how == "recover":
        crash(event)
    else:
        tunnels.stop("ngrok")
    with monkeypatch.context() as patch:
        _disk_full_after_the_launch(patch, event, _break_everything)
        if how == "recover":
            tunnels.check()
            assert "程序編號無法寫入" in tunnels.status()["last_error"] and tunnels.status()["state"] == "retrying"
        else:
            with pytest.raises(tunnels.TunnelError, match="程序編號無法寫入"):
                tunnels.start("ngrok", 8000, None)
            assert tunnels.status()["state"] == "stopped"
        assert not event.running["ngrok"] and child.wait(timeout=10) is not None


def test_confirming_a_running_tunnel_does_not_stop_it_when_the_disk_fails(running, monkeypatch):
    """程序編號早就記在磁碟上了。"""
    with monkeypatch.context() as patch:
        _break_everything(patch)
        tunnels.start("ngrok", 8000, None)
        assert running.running["ngrok"] and tunnels.status()["unsaved"]


@pytest.mark.parametrize("how", ["ended", "expired"])
def test_event_mode_that_ends_right_before_the_recovery_is_recorded(event, clock, monkeypatch, how):
    """啟動後的檢查已經通過，取得鎖之前活動模式結束：這次恢復不算數。"""
    crash(event)
    real, calls = tunnels._still_approved, []

    def approved(*arguments):
        calls.append(1)
        result = real(*arguments)
        if len(calls) == 4:  # 檢查開始、啟動之前、啟動之後、鎖裡面
            tunnels.end_event_mode() if how == "ended" else later(clock, 9 * HOUR)
        return result

    monkeypatch.setattr(tunnels, "_still_approved", approved)
    tunnels.check()
    assert len(calls) == 4 and not event.running["ngrok"] and tunnels.status()["blocked"] == "crashed"


def test_no_automatic_restart_while_an_older_process_may_still_run(running, clock, monkeypatch, child):
    """上次的程序屬於別份安裝，不能由這裡結束，admin 例外啟動了新的；新的中斷之後，不可由背景工作再開一個，舊的結束之後也一樣。"""
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: None)
    data = record()
    data["process"]["owner"] = "another-installation"
    write_state(json.dumps(data))
    crash(running)
    tunnels.start("ngrok", 8000, None, tunnels.leftover_state())
    starts = len(running.starts)
    running.running["ngrok"] = False
    for _ in range(3):
        tunnels.check()
        later(clock, 60)
    assert len(running.starts) == starts and tunnels.status()["leftover"] is True
    child.kill()
    child.wait()
    later(clock, 600)
    tunnels.check()
    assert tunnels.status()["leftover"] is False
    assert len(running.starts) == starts and not running.running["ngrok"]  # 例外啟動沒有自動恢復的授權
    tunnels.start("ngrok", 8000, None)
    assert tunnels.status()["auto_recover"] is True


def test_copied_record_never_ends_the_process_of_the_other_installation(running, monkeypatch, child, tmp_path):
    """同一台主機上，把受保護資料夾複製到另一份安裝：那個程序正在為原本的安裝服務。"""
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    original, content = config.MFA_SECRETS_DIR, state_file().read_text(encoding="utf-8")
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "copied")
    tunnels.private_dir.ensure()  # Windows 上直接複製的資料夾權限不對，連讀都不會讀
    write_state(content)
    tunnels.load()
    assert child.poll() is None and not recovered(running)
    assert tunnels.status()["leftover"] is True  # 只提醒
    assert not leftover_process.end_all() and child.poll() is None
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", original)
    crash(running)
    assert child.wait(timeout=10) is not None


def test_leftover_is_the_reason_event_mode_ended(event, monkeypatch, audits):
    with monkeypatch.context() as patch:
        patch.setattr(leftover_process, "end", lambda _one: leftover_process.FAILED)
        crash(event)
    assert tunnels.status()["event_ended"] == "leftover"
    assert reasons(audits, "活動模式結束") == ["上次留下的通道程序還沒有確定結束"]


def test_damaged_process_note_is_a_warning(fake):
    config.TUNNEL_PROCESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.TUNNEL_PROCESS_FILE.write_text("{", encoding="utf-8")
    tunnels.load()
    assert tunnels.status()["leftover"] is True
    with pytest.raises(tunnels.TunnelError, match="例外啟動"):
        tunnels.start("ngrok", 8000, None)
    assert tunnels.status()["leftover"] is True
    tunnels.dismiss_leftovers(tunnels.leftover_state(), None)
    assert tunnels.status()["leftover"] is False and not config.TUNNEL_PROCESS_FILE.exists()


def test_clearing_the_data_ends_the_leftover_process_first(running, monkeypatch, child):
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        patch.setattr(leftover_process, "end", lambda _one: leftover_process.FAILED)
        with pytest.raises(OSError, match="沒有確定結束"):
            clear_data._cancel_tunnel_approval()
        assert state_file().exists()
    clear_data._cancel_tunnel_approval()
    assert child.wait(timeout=10) is not None and not state_file().exists()


def test_reset_reports_a_process_that_may_still_run(running, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(leftover_process, "end", lambda _one: leftover_process.FAILED)
        with pytest.raises(ValueError, match="無法確認 ngrok 已經停止"):
            reset._reset_ngrok()


# ── API：權限、再次驗證與期限 ────────────────────────────────

@pytest.fixture
def passwords(monkeypatch):
    monkeypatch.setattr(auth, "verify_credentials", lambda _name, password, _scope=None: password == PASSWORD)


def _open(client, minutes=480, **changes):
    body = {"minutes": minutes, "password": PASSWORD, "code": changes["code"] if "code" in changes else next_code()}
    return client.post(EVENT_API, json={key: value for key, value in {**body, **changes}.items() if value is not None})


def test_admin_opens_extends_and_ends_event_mode(admin, running, passwords, audits):
    opened = _open(admin, minutes=None)
    assert opened.status_code == 200 and opened.json() == {"extended": False, "minutes": 480}
    status = admin.get(STATUS).json()
    assert status["mode"] == "event" and 0 < status["event_remaining"] <= 8 * HOUR and status["event_unavailable"] is None
    assert _open(admin, 720).json() == {"extended": True, "minutes": 720}
    assert admin.delete(EVENT_API).status_code == 200
    assert admin.get(STATUS).json()["mode"] == "safe" and running.running["ngrok"]
    entries = [(entry["actor"], entry["action"], entry["detail"]) for entry in audits if "活動模式" in entry["action"]]
    assert [entry[:2] for entry in entries] == [("admin", "開啟或延長活動模式")] * 2 + [("admin", "提早結束活動模式")]
    assert [entry[2]["change"] for entry in entries[:2]] == ["開啟", "延長"]
    assert PASSWORD not in str(audits) and "ngrok-token-value" not in str(audits)


def test_every_time_needs_password_and_a_new_code(admin, running, passwords):
    """admin 這次登入已經在 10 分鐘內通過「連線」範圍的再次驗證，仍然不能沿用。"""
    for missing in ({"code": None}, {"code": ""}):
        refused = _open(admin, **missing)
        assert refused.status_code == 403 and refused.json()["reason"] == "step_up_required"
    assert _open(admin, password=None).status_code == 400
    assert _open(admin, password="wrong").status_code in (401, 403)
    assert _open(admin, code="000000x").status_code in (400, 401, 403)
    assert tunnels.status()["mode"] == "safe"
    code = next_code()
    assert _open(admin, code=code).status_code == 200
    expires = tunnels.status()["event_expires_at"]
    assert _open(admin, 720, code=code).status_code != 200  # 延長也不能重複使用同一組
    assert _open(admin, 720, code=None).status_code == 403
    assert tunnels.status()["event_expires_at"] == expires


@pytest.mark.parametrize("minutes, status", [
    (29, 422), (30, 200), (1440, 200), (1441, 422), (0, 422), (-60, 422), ("480", 422), (480.5, 422), (True, 422), (10**12, 422)])
def test_duration_limits(admin, running, passwords, minutes, status):
    assert _open(admin, minutes).status_code == status
    assert tunnels.status()["mode"] == ("event" if status == 200 else "safe")


def test_no_tunnel_no_event_mode_and_the_code_is_not_used_up(admin, fake, passwords):
    code = next_code()
    refused = _open(admin, code=code)
    assert refused.status_code == 409 and "請先由 admin 啟動對外通道" in refused.json()["detail"]
    tunnels.start("ngrok", 8000, None)
    assert _open(admin, code=code).status_code == 200


def test_tunnel_stopped_during_the_verification(admin, running, passwords, monkeypatch):
    real = tunnels.open_event_mode

    def stopped_first(minutes, approval):
        tunnels.stop("ngrok")
        return real(minutes, approval)

    monkeypatch.setattr(tunnels, "open_event_mode", stopped_first)
    assert _open(admin).status_code == 409 and tunnels.status()["mode"] == "safe" and not state_file().exists()


def test_another_tunnel_started_during_the_verification_is_not_covered(admin, running, passwords, monkeypatch):
    real = tunnels.open_event_mode

    def replaced_first(minutes, approval):
        tunnels.stop("ngrok")
        tunnels.start("cloudflare", 8000, None)
        return real(minutes, approval)

    monkeypatch.setattr(tunnels, "open_event_mode", replaced_first)
    refused = _open(admin)
    assert refused.status_code == 409 and "重新啟動" in refused.json()["detail"] and tunnels.status()["mode"] == "safe"


def test_other_accounts_cannot_manage_event_mode(event, passwords, monkeypatch):
    monkeypatch.setattr(auth, "_sessions", {})
    staff = TestClient(main.app)
    staff.cookies.set(config.SESSION_COOKIE_NAME, operator_session("staff"))
    staff.headers["X-CSRF-Token"] = staff.get("/api/auth/csrf").json()["token"]
    assert staff.post(EVENT_API, json={"minutes": 480, "password": PASSWORD}).status_code == 403
    assert staff.delete(EVENT_API).status_code == 403 and staff.post(NOTICE_API).status_code == 403
    assert staff.get(STATUS).json()["mode"] == "event" and tunnels.status()["policy_notice"] is False
    visitor = TestClient(main.app)
    assert visitor.post(EVENT_API, json={}).status_code in (401, 403)
    assert visitor.delete(EVENT_API).status_code in (401, 403)


@pytest.mark.parametrize("api", [NGROK_API, CF_API])
def test_stop_button_ends_event_mode(admin, fake, passwords, api):
    tunnels.start("ngrok" if api == NGROK_API else "cloudflare", 8000, None)
    assert _open(admin).status_code == 200
    assert admin.post(f"{api}/stop").status_code == 200
    assert tunnels.status()["mode"] == "safe" and not state_file().exists()


# ── 升級後的提醒 ────────────────────────────────────────────

def test_policy_notice_stays_until_admin_confirms(admin, fake):
    tunnels.load()
    assert admin.get(STATUS).json()["policy_notice"] is True
    assert admin.post(NOTICE_API).status_code == 200
    tunnels.load()
    assert admin.get(STATUS).json()["policy_notice"] is False


def test_policy_notice_that_cannot_be_saved_comes_back(admin, fake, monkeypatch):
    tunnels.load()
    with monkeypatch.context() as patch:
        _break_folder(patch)
        assert admin.post(NOTICE_API).status_code == 500
    assert tunnels.status()["policy_notice"] is True


def test_event_record_holds_no_credentials(event):
    text = state_file().read_text(encoding="utf-8")
    assert "ngrok-token-value" not in text and "this-machine" not in text and PASSWORD not in text


def test_records_do_not_reveal_the_folder(event):
    assert str(Path(config.MFA_SECRETS_DIR)) not in state_file().read_text(encoding="utf-8")
