"""主機時間異常時的限時取件（P2-01、A20、A21）：校時、時區、睡眠、休眠、離線開機、時間紀錄與 admin 確認。"""
import json
import os
import time

import pytest

from app import config, pickup_access, pickup_clock, pickup_sessions
from pickup_helpers import HOUR, change_session, host_time, name_of, open_session, seen, session, shop, writes  # noqa: F401
from test_pickup_sessions import A, B, C, D, OLD, _states, _usable, event  # noqa: F401

DAY = 24 * HOUR


def _clock():
    return pickup_access.status()["clock"]


def _confirm():
    clock = pickup_sessions.overview()["clock"]
    return pickup_sessions.confirm_clock(clock["problem"], clock["expiring"], clock["offset"])


# ── 正常情況 ───────────────────────────────────────────────

def test_time_zone_changes_do_nothing(event, monkeypatch):  # noqa: F811
    """期限以 UTC 秒保存；改變時區不改變主機時間的 UTC 值。"""
    for zone in ("Asia/Taipei", "America/New_York", "UTC"):
        monkeypatch.setenv("TZ", zone)
        if hasattr(time, "tzset"):
            time.tzset()
        pickup_access.check_expiry()
        assert _usable(event) == [True] * 3 and _clock() is None
    monkeypatch.undo()
    if hasattr(time, "tzset"):
        time.tzset()


@pytest.mark.parametrize("seconds", [-55, 55])
def test_small_corrections_are_normal(event, seconds):  # noqa: F811
    event.clock.go(HOUR)
    event.clock.adjust(seconds)
    pickup_access.check_expiry()
    assert _usable(event) == [True] * 3 and _clock() is None


def test_small_corrections_backwards_never_revive_an_expired_photo(event):  # noqa: F811
    event.clock.go(3 * HOUR)
    event.clock.adjust(-55)
    assert _usable(event) == [False] * 3 and _states(event) == ["expired"] * 3


def test_slow_drift_does_not_add_up(event):  # noqa: F811
    """計時器和主機時間每小時差 40 秒：基準持續更新，不會累積成異常。"""
    change_session(event.id, 100)
    for _ in range(48):
        event.clock.timer -= 40
        event.clock.go(HOUR)
    assert _clock() is None and _usable(event) == [True] * 3


@pytest.mark.parametrize("off", [60, 8 * HOUR])
def test_shutdown_and_normal_boot(event, off):  # noqa: F811
    event.clock.go(HOUR)
    event.clock.boot(event, off)
    assert _clock() is None and _usable(event) == [off < 2 * HOUR] * 3


# ── 往回 ───────────────────────────────────────────────────

def test_clock_set_back_refuses_limited_pickups_until_it_recovers(event):  # noqa: F811
    event.clock.go(HOUR)
    event.clock.adjust(-2 * HOUR)
    event.clock.go(60)
    assert _clock() == "behind" and _usable(event) == [False] * 3 and _states(event) == ["active"] * 3
    assert event.usable(event.codes[OLD])  # 不限期限的不受影響
    assert pickup_access.photo_state(A)["pickup"] == "clock"
    event.clock.adjust(2 * HOUR)
    pickup_access.check_expiry()
    assert _clock() is None and _usable(event) == [True] * 3


def test_offline_boot_with_an_early_clock(event):  # noqa: F811
    """開機時主機時間比關機前早（電池沒電）：先拒絕限時取件，校時追上後自動恢復，不需要連線到外部時間服務。"""
    event.clock.go(HOUR)
    event.clock.boot(event, off=600, error=-30 * DAY)
    event.clock.go(300)
    assert _clock() == "behind" and _usable(event) == [False] * 3 and event.usable(event.codes[OLD])
    event.clock.adjust(30 * DAY)  # 自動校時
    pickup_access.check_expiry()
    assert _clock() is None and _usable(event) == [True] * 3


def test_restarting_while_the_clock_is_behind_keeps_the_later_time(event):  # noqa: F811
    event.clock.go(HOUR)
    event.clock.adjust(-2 * HOUR)
    pickup_access.check_expiry()
    event.clock.boot(event, off=30)
    assert _clock() == "behind" and _usable(event) == [False] * 3


# ── 往前、睡眠與休眠 ─────────────────────────────────────────

def test_clock_set_forward_refuses_only_what_would_expire(event):  # noqa: F811
    pickup_sessions.limit(A, seen(A)[A], int(event.clock.wall) + 10 * HOUR, pickup_sessions.EVERY_TIME)
    event.clock.adjust(5 * HOUR)
    event.clock.go(10)
    assert _clock() == "ahead" and _usable(event) == [True, False, False]
    assert _states(event) == ["active"] * 3  # 不能確定，不記為過期
    event.clock.adjust(-5 * HOUR)
    pickup_access.check_expiry()
    assert _clock() is None and _usable(event) == [True] * 3


def test_when_both_clocks_pass_the_deadline_it_is_recorded(event):  # noqa: F811
    event.clock.adjust(5 * HOUR)
    event.clock.go(3 * HOUR)
    assert _clock() == "ahead" and _states(event) == ["expired"] * 3
    event.clock.adjust(-5 * HOUR)
    pickup_access.check_expiry()
    assert _clock() is None and _usable(event) == [False] * 3


@pytest.mark.parametrize("counted", [True, False])
@pytest.mark.parametrize("hours", [1, 8])
def test_sleep_and_hibernation(event, counted, hours):  # noqa: F811
    """計時器包含睡眠時照常判斷；不包含時喚醒看起來像時間往前跳，只有跨過期限的要 admin 確認一次。"""
    if counted:
        event.clock.go(hours * HOUR)
    else:
        event.clock.adjust(hours * HOUR)
        pickup_access.check_expiry()
    assert _usable(event) == [hours == 1] * 3 and _clock() == (None if counted else "ahead")
    if not counted:
        assert _states(event) == ["active"] * 3
        assert _confirm() == (3 if hours == 8 else 0)
    assert _clock() is None and _states(event) == ["active" if hours == 1 else "expired"] * 3


def test_forward_jump_is_remembered_after_a_restart(event):  # noqa: F811
    event.clock.adjust(5 * HOUR)
    pickup_access.check_expiry()
    event.clock.boot(event, off=60)
    assert _clock() == "ahead" and _usable(event) == [False] * 3 and _states(event) == ["active"] * 3
    assert _confirm() == 3
    event.restart()
    assert _clock() is None and _states(event) == ["expired"] * 3


# ── 異常期間 ────────────────────────────────────────────────

@pytest.mark.parametrize("shift", [-2 * HOUR, 5 * HOUR])
def test_photos_taken_while_the_clock_is_wrong(event, shift):  # noqa: F811
    """照常收件並歸入場次；恢復正常後照原本的期限，不會變成不限期限或延遲照片。"""
    event.clock.adjust(shift)
    pickup_access.check_expiry()
    code = event.take(D)
    assert not event.usable(code) and not pickup_access.intake_open() and D not in event.codes_file()
    assert event.record(D)["session_id"] == event.id and event.record(D)["state"] == "active"
    event.clock.adjust(-shift)
    pickup_access.check_expiry()
    assert event.usable(code)
    event.clock.go(3 * HOUR)
    assert event.record(D)["state"] == "expired"


@pytest.mark.parametrize("shift", [-2 * HOUR, 5 * HOUR])
def test_deadlines_cannot_be_set_while_the_clock_is_wrong(event, shift):  # noqa: F811
    event.clock.adjust(shift)
    before = event.access()
    for attempt in (
        lambda: open_session("第二天", 20), lambda: change_session(event.id, 20),
        lambda: pickup_sessions.limit(OLD, seen(OLD)[OLD], int(event.clock.wall) + HOUR, pickup_sessions.EVERY_TIME),
        lambda: pickup_sessions.move(seen(OLD), event.id, session(event.id)["version"], pickup_sessions.EVERY_TIME),
    ):
        with pytest.raises(pickup_access.ChangedError, match="主機時間"):
            attempt()
    assert event.access() == before
    pickup_sessions.revoke(event.id, session(event.id)["version"])  # 停用不必等時間正常
    assert _states(event) == ["revoked"] * 3


# ── 確認主機時間 ─────────────────────────────────────────────

def test_confirming_never_revives_an_expired_photo(event):  # noqa: F811
    """A21：之前的時間錯得太快，調回正確時間並確認後，已過期的仍然過期，只有延長能恢復。"""
    event.clock.go(3 * HOUR)
    late = event.take(D)
    event.clock.adjust(-2.5 * HOUR)
    assert _clock() == "behind"
    assert _confirm() == 0 and _clock() is None
    for _ in range(2):
        assert _usable(event) == [False] * 3 and not event.usable(late) and not pickup_access.intake_open()
        event.restart()
    change_session(event.id, 5)
    assert _usable(event) == [True] * 3 and not event.usable(late)


def test_confirming_shows_what_expires_and_refuses_when_that_changed(event):  # noqa: F811
    event.clock.go(3 * HOUR - 30)
    event.clock.adjust(-HOUR)
    event.clock.go(40)  # 確實已經過了期限，只是主機時間往回
    assert _states(event) == ["active"] * 3 and pickup_sessions.overview()["clock"] == {"problem": "behind", "expiring": 3, "offset": pickup_clock.offset()}
    for wrong in (("behind", 0), ("ahead", 3)):
        with pytest.raises(pickup_access.ChangedError):
            pickup_sessions.confirm_clock(*wrong, pickup_clock.offset())
    assert _clock() == "behind"
    assert _confirm() == 3 and _states(event) == ["expired"] * 3 and _clock() is None
    event.restart()
    assert _clock() is None and _states(event) == ["expired"] * 3


@pytest.mark.parametrize("broken", [config.PICKUP_ACCESS_FILE.name, config.PICKUP_CLOCK_FILE_NAME])
def test_confirmation_that_cannot_be_saved(event, writes, broken):  # noqa: F811
    event.clock.go(3 * HOUR - 30)
    event.clock.adjust(-HOUR)
    event.clock.go(40)
    writes.broken = {broken}
    with pytest.raises(OSError):
        _confirm()
    assert _clock() == "behind" and _usable(event) == [False] * 3
    writes.broken = set()
    _confirm()
    event.restart()
    assert _clock() is None and _states(event) == ["expired"] * 3


# ── 時間紀錄 ────────────────────────────────────────────────

@pytest.mark.parametrize("content", [b"", b"{}", b'{"format": 1, "seen_at": "x", "doubt": null}', b'{"format": 1, "seen_at": 5, "doubt": "other"}'])
def test_damaged_clock_file_is_rebuilt(event, content):  # noqa: F811
    (event.private / config.PICKUP_CLOCK_FILE_NAME).write_bytes(content)
    event.restart()
    pickup_access.check_expiry()
    assert _clock() == "rebuilt" and _usable(event) == [True] * 3
    assert json.loads((event.private / config.PICKUP_CLOCK_FILE_NAME).read_bytes())["doubt"] == "rebuilt"


def test_clock_file_from_a_newer_version_stops_pickup(event):  # noqa: F811
    path = event.private / config.PICKUP_CLOCK_FILE_NAME
    path.write_bytes(b'{"format": 2}')
    event.restart()
    assert pickup_access.problem() and path.read_bytes() == b'{"format": 2}'


def test_time_is_saved_every_minute_only_while_deadlines_remain(event, writes):  # noqa: F811
    writes.start()
    for _ in range(24):
        event.clock.go(5)
    assert writes.log == [config.PICKUP_CLOCK_FILE_NAME] * 2
    event.clock.go(3 * HOUR)
    writes.start()
    for _ in range(24):
        event.clock.go(5)
    assert writes.log == []


def test_clock_that_cannot_be_saved_is_reported(event, writes):  # noqa: F811
    writes.broken = {config.PICKUP_CLOCK_FILE_NAME}
    event.clock.go(120)
    assert pickup_access.status()["clock_unsaved"] and _usable(event) == [True] * 3
    writes.broken = set()
    event.clock.go(5)
    assert not pickup_access.status()["clock_unsaved"]


def test_restoring_while_running_keeps_the_timer(event):  # noqa: F811
    """還原備份時服務沒有停止：時間往回的異常不會因為重新載入而消失。"""
    event.clock.go(HOUR)
    event.clock.adjust(-2 * HOUR)
    pickup_access.load()
    assert _clock() == "behind"
    event.clock.adjust(7 * HOUR)
    pickup_access.load()
    assert _clock() == "ahead"


@pytest.mark.skipif(os.name == "nt", reason="Windows 的計時器本來就包含睡眠，沒有另外的時鐘可以比較")
def test_the_timer_counts_sleep():
    assert abs(pickup_clock._timer() - time.clock_gettime(time.CLOCK_BOOTTIME)) < 1
