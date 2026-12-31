"""紀錄不完整、互相矛盾或時間小幅改變時，不能因此放寬期限；照片歸入到達當時的場次。"""
import asyncio
import json

import pytest

from app import (
    config, intake_gate, photo_library, pickup_access, pickup_codes, pickup_data, pickup_records, pickup_recovery,
    pickup_sessions, watcher,
)
from pickup_helpers import (  # noqa: F401 — fixture 由 pytest 依名稱取用
    HOUR, UNLIMITED, Crash, Snapshot, change_session, host_time, name_of, open_session, open_shown, seen, session, shop, writes,
)
from test_pickup_sessions import A, ACCESS, B, C, CLOCK, D, GUARD, LEDGER, OLD, _lose, _revoke, _states, _usable, event  # noqa: F401


def _crash_at_every_write(shop, writes, operation):  # noqa: F811
    """在每一個寫入點之前與之後中斷，再重新啟動；依序交出 (第幾次, 前後, 共幾次)。"""
    start = Snapshot(shop)
    writes.start()
    operation()
    steps = len(writes.log)
    for step in range(1, steps + 1):
        for when in ("before", "after"):
            start.restore()
            writes.start()
            shop.restart()
            writes.start((step, when))
            with pytest.raises(Crash):
                operation()
            writes.start()
            shop.restart()
            yield step, when


# ── 開放到一半（B1）──────────────────────────────────────────

def test_upgrade_that_did_not_finish_asks_for_the_deadline_again(shop, host_time, writes):  # noqa: F811
    """第一次選不限期限但中斷，第二次指定期限：以第二次為準。"""
    shop.upgrade_from({A: "AAAAAA"})
    shop.restart()
    until, interrupted = int(host_time.wall) + HOUR, 0
    for at in _crash_at_every_write(shop, writes, shop.confirm_upgrade):
        status = pickup_access.status()
        if not status["upgrade"]:
            continue  # 已經完成
        interrupted += 1
        assert not shop.usable("AAAAAA") and pickup_access._data.limited is None, at
        with pytest.raises(pickup_access.TermsRequiredError):
            pickup_access.confirm_upgrade(status["upgrade"]["token"])
        assert pickup_access.confirm_upgrade(status["upgrade"]["token"], {"until": until}) == 1
        assert shop.record(A)["until"] == until and shop.usable("AAAAAA"), at
    assert interrupted >= 3


def test_opening_that_did_not_finish_asks_for_the_deadline_again(event, writes):  # noqa: F811
    _lose(event, ACCESS)
    event.restart()
    until, interrupted = int(event.clock.wall) + HOUR, 0
    for at in _crash_at_every_write(event, writes, lambda: open_shown([A])):
        if event.usable(event.codes[A]):
            continue
        interrupted += 1
        assert open_shown([A], {"until": until}) == 1 and event.record(A)["until"] == until, at
    assert interrupted >= 2


def test_reissue_that_did_not_finish_asks_for_the_deadline_again(event, writes):  # noqa: F811
    _revoke(event)
    until, interrupted = int(event.clock.wall) + HOUR, 0
    for at in _crash_at_every_write(event, writes, lambda: pickup_codes.reissue(A, seen(A)[A], True, UNLIMITED)):
        if event.record(A)["state"] == "active":
            continue
        interrupted += 1
        with pytest.raises(pickup_access.TermsRequiredError):
            pickup_codes.reissue(A, seen(A)[A], True)
        assert pickup_codes.reissue(A, seen(A)[A], True, {"until": until})["pickup_until"] == until, at
    assert interrupted >= 2


# ── 整場停用（B2）────────────────────────────────────────────

def test_a_revoked_session_never_issues_codes_again(event, writes):  # noqa: F811
    """停用寫到一半：只要有照片停用了，場次就不再發出能用的取件碼。"""
    for at in _crash_at_every_write(event, writes, lambda: _revoke(event)):
        ended = [state == "revoked" for state in _states(event)]
        assert ended in ([True] * 3, [False] * 3) and session(event.id)["revoked"] is ended[0], at
        assert event.usable(event.take(D)) is not ended[0], at


@pytest.mark.parametrize("lost", [None, GUARD])
def test_an_older_access_file_does_not_bring_a_revoked_session_back(event, lost):  # noqa: F811
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    _revoke(event)
    config.PICKUP_ACCESS_FILE.write_bytes(old)
    if lost:
        _lose(event, lost)
    event.restart()
    assert session(event.id)["revoked"] and _states(event) == ["revoked"] * 3
    assert not event.usable(event.take(D))
    with pytest.raises(pickup_access.ChangedError):
        change_session(event.id, 9)


def test_revocation_that_history_could_not_record_is_kept_with_the_access_file(event, writes):  # noqa: F811
    writes.broken = {LEDGER}
    _revoke(event)
    writes.broken = set()
    event.restart()
    assert session(event.id)["revoked"] and pickup_records.read_ledger().session_ended(event.id)


# ── 損壞與矛盾的紀錄（B3、B4、M5）─────────────────────────────

@pytest.mark.parametrize("change", [
    {"until": None}, {"until": 4_000_000_000}, {"until": True}, {"until": "9"},
])
def test_a_damaged_session_deadline_never_becomes_unlimited(event, change):  # noqa: F811
    content = event.access()
    content["sessions"][event.id].update(change)
    config.PICKUP_ACCESS_FILE.write_text(json.dumps(content), encoding="utf-8")
    event.restart()
    event.clock.go(4 * HOUR)
    assert _usable(event) == [False] * 3 and not event.usable(event.take(D))


def test_the_earlier_deadline_counts_when_two_records_disagree(event):  # noqa: F811
    content, until = event.access(), session(event.id)["until"]
    content["sessions"][event.id].update(until=until + HOUR, ends_at=until)
    config.PICKUP_ACCESS_FILE.write_text(json.dumps(content), encoding="utf-8")
    event.restart()
    assert session(event.id)["until"] == until and _usable(event) == [True] * 3
    state = event.state()
    event.restart()
    assert event.state() == state


def test_an_older_guard_cannot_undo_a_later_change(event):  # noqa: F811
    """延長、再縮短都已完成；只有確認紀錄退回延長之前，不能回到比較晚的期限。"""
    old = (event.private / GUARD).read_bytes()
    change_session(event.id, 5)
    change_session(event.id, 0.5, 0)
    until = session(event.id)["until"]
    (event.private / GUARD).write_bytes(old)
    event.restart()
    assert session(event.id)["until"] == until == event.clock.wall + HOUR // 2
    event.clock.go(HOUR)
    assert _usable(event) == [False] * 3


def test_photos_received_after_a_change_prove_that_it_finished(event):  # noqa: F811
    old = (event.private / GUARD).read_bytes()
    second = open_session("下半場", 6)
    code = event.take(D)
    (event.private / GUARD).write_bytes(old)
    event.restart()
    assert second in pickup_access._data.sessions and event.record(D)["session_id"] == second
    assert pickup_recovery.intake_terms(pickup_access._data).get("reason") == "intake-unknown"  # 兩份紀錄的場次不同
    event.clock.go(8 * HOUR)
    assert not event.usable(code)


def _formats(shop):  # noqa: F811
    return [shop.access()["format"], *(json.loads((shop.private / name).read_text(encoding="utf-8"))["format"] for name in (GUARD, LEDGER))]


def test_unknown_history_is_not_written_in_the_old_format(event):  # noqa: F811
    """四份紀錄都遺失：無法確認有沒有用過限時取件，舊版不能讀成不限期限。"""
    _lose(event, ACCESS, GUARD, LEDGER, CLOCK)
    event.restart()
    assert pickup_access._data.limited is None and _formats(event) == [2, 2, 2]


def test_a_confirmed_upgrade_goes_back_to_the_old_format(shop):  # noqa: F811
    """第一次升級：確認之前不知道；admin 確認來源並選擇不限期限之後，和沒有用過限時取件的主機相同。"""
    shop.upgrade_from({A: "AAAAAA"})
    shop.restart()
    assert _formats(shop) == [2, 2, 2]
    shop.confirm_upgrade()
    shop.restart()
    assert pickup_access._data.limited is False and _formats(shop) == [1, 1, 1] and shop.usable("AAAAAA")


def test_a_backup_with_photos_but_no_records_needs_a_choice(shop):  # noqa: F811
    """備份裡只有照片：不知道當時有沒有期限。"""
    shop.restart()
    current = pickup_recovery.Result(pickup_access._data, pickup_access._ledger, [], False, [])
    ledger = pickup_records.Ledger.new(complete=True)
    assert pickup_recovery.merge(current, None, {}, {A: (3, "0" * 64)}, {}, ledger).limited is None
    assert pickup_recovery.merge(current, None, {}, {}, {}, ledger).limited is False


# ── 主機時間小幅改變（M2、M6）─────────────────────────────────

def test_a_refused_code_stays_refused_when_the_clock_is_corrected(event):  # noqa: F811
    """背景檢查之前已經拒絕過：時間往回校正幾秒，同一個取件碼也不會又能用。"""
    until = session(event.id)["until"]
    event.clock.go(until - event.clock.wall - 2)
    event.clock.go(3, check=False)
    assert _usable(event) == [False] * 3
    event.clock.adjust(-10)
    assert _usable(event) == [False] * 3
    pickup_access.check_expiry()
    assert _states(event) == ["expired"] * 3


def test_a_forward_jump_does_not_move_the_trusted_time(event):  # noqa: F811
    event.clock.adjust(5 * HOUR)
    assert _usable(event) == [False] * 3
    event.clock.adjust(-5 * HOUR)
    assert _usable(event) == [True] * 3


def test_changes_use_the_same_time_as_pickup(event, monkeypatch):  # noqa: F811
    """取件已經因為到期而拒絕：延長要每次驗證，不能照較早的主機時間當成還沒到期。"""
    until = session(event.id)["until"]
    event.clock.go(until - event.clock.wall + 1, check=False)
    assert _usable(event) == [False] * 3
    event.clock.adjust(-10)
    version, wanted = session(event.id)["version"], until + HOUR
    assert pickup_sessions.plan_change(event.id, version, wanted, 0, False).check == pickup_sessions.EVERY_TIME
    assert pickup_sessions.plan_limit(A, seen(A)[A], wanted).check == pickup_sessions.EVERY_TIME
    with pytest.raises(pickup_access.ChangedError, match="已經停用或超過"):
        pickup_sessions.plan_move(seen(OLD), event.id, version)


def test_shortening_uses_the_time_that_was_checked(event, monkeypatch):  # noqa: F811
    """判斷之後時間才跨過新的期限：不能沒有確認張數就讓照片過期。"""
    wall, version = int(event.clock.wall), session(event.id)["version"]
    real = pickup_sessions.plan_change

    def plan(*args):
        found = real(*args)
        event.clock.wall += 5
        return found

    monkeypatch.setattr(pickup_sessions, "plan_change", plan)
    assert pickup_sessions.change(event.id, version, wall + 3, 0, False, pickup_sessions.NO_CHECK) == 0
    assert _states(event) == ["active"] * 3 and _usable(event) == [False] * 3


# ── 照片到達當時的場次（M1）───────────────────────────────────

@pytest.mark.parametrize("change", ["next", "unlimited", "revoke"])
def test_photos_belong_to_the_session_when_they_arrived(event, change, monkeypatch):  # noqa: F811
    """檔案已經到達、還在等寫入完成時切換場次：仍然歸入到達時的場次。"""
    monkeypatch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.01)
    event.photo(D)
    taken = []

    async def on_photo(name):
        if change == "next":
            open_session("下半場", 9)
        elif change == "unlimited":
            pickup_access.set_unlimited_intake(pickup_access.intake_version())
        else:
            _revoke(event)
        taken.append(await photo_library.receive(name, intake_gate.generation(), watcher.arrival(name)))

    async def arrive():
        handler = watcher.PhotoHandler(on_photo, asyncio.get_running_loop(), on_arrival=pickup_access.arrival)
        await asyncio.to_thread(handler._handle_new_file, config.INCOMING_DIR / D)
        for _ in range(500):
            if taken:
                return
            await asyncio.sleep(0.01)

    asyncio.run(arrive())
    record = event.record(taken[0][0])
    assert record["session_id"] == event.id and not watcher.receiving()
    assert (record["state"], record["reason"]) == (("held", "session-revoked") if change == "revoke" else ("active", None))


def test_uploads_belong_to_the_session_when_they_started(event):  # noqa: F811
    def save():
        open_session("下半場", 9)
        return event.photo(D)

    name, code = asyncio.run(photo_library.save_and_publish(save, "upload"))
    assert event.record(name)["session_id"] == event.id and event.usable(code)


@pytest.mark.parametrize("arrived", ["", "0" * 16])
def test_photos_whose_session_is_unknown_are_paused(event, arrived):  # noqa: F811
    event.photo(D)
    assert not event.usable(pickup_codes.issue_code(D, arrived).code)
    assert (event.record(D)["state"], event.record(D)["reason"]) == ("held", pickup_data.INTAKE_UNKNOWN)


# ── 開放時剛好到期（N2）──────────────────────────────────────

def test_opening_while_the_deadline_passes_is_not_an_error(event, monkeypatch):  # noqa: F811
    (event.private / GUARD).unlink()
    event.restart()
    real, until = pickup_access.check_open, session(event.id)["until"]

    def check(*args):
        chosen = real(*args)
        event.clock.go(until - event.clock.wall + 1, check=False)
        return chosen

    monkeypatch.setattr(pickup_access, "check_open", check)
    assert open_shown([A]) == 1 and not event.usable(event.codes[A])
