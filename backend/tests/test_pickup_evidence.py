"""紀錄不完整、互相矛盾或時間小幅改變時，不能因此放寬期限；照片歸入到達當時的場次。"""
import asyncio
import json

import pytest

from app import (
    config, intake_gate, photo_library, pickup_access, pickup_arrivals, pickup_clock, pickup_codes, pickup_data, pickup_records, pickup_recovery,
    pickup_sessions, watcher,
)
from pickup_helpers import (  # noqa: F401 — fixture 由 pytest 依名稱取用
    HOUR, UNLIMITED, Crash, Snapshot, change_session, host_time, move, name_of, open_session, open_shown, seen, session, shop, write_access, writes,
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
@pytest.mark.parametrize("sealed", [True, False])
def test_a_damaged_session_deadline_never_becomes_unlimited(event, change, sealed):  # noqa: F811
    content = event.access()
    content["sessions"][event.id].update(change)
    write_access(content, sealed=sealed)
    event.restart()
    event.clock.go(4 * HOUR)
    assert _usable(event) == [False] * 3 and not event.usable(event.take(D))


def test_the_earlier_deadline_counts_when_two_records_disagree(event):  # noqa: F811
    content, until = event.access(), session(event.id)["until"]
    content["sessions"][event.id].update(until=until + HOUR, ends_at=until)
    write_access(content)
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
    assert pickup_sessions.plan_change(event.id, version, wanted, 0, None).check == pickup_sessions.EVERY_TIME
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
    assert pickup_sessions.change(event.id, version, wall + 3, 0, None, pickup_sessions.NO_CHECK) == 0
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
        taken.append(await photo_library.receive(name, intake_gate.generation(), lambda: pickup_access.same_arrival(watcher.arrivals(name))))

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
    assert not event.usable(pickup_codes.issue_code(D, pickup_access.Arrival(arrived, False, 0)).code)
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
    assert open_shown([A], {"until": until}) == 1 and not event.usable(event.codes[A])


# ── 第 2 輪審查：內容缺了一部分 ───────────────────────────────

def _damage(event, change) -> None:  # noqa: F811
    content = event.access()
    change(content, content["grants"][pickup_access._data.current(A)[1]])
    write_access(content, sealed=False)
    event.restart()


@pytest.mark.parametrize("change", [
    lambda content, grant: grant.update(until=None),
    lambda content, grant: grant.update(until=4_000_000_000),
    lambda content, grant: grant.pop("issued_at"),
    lambda content, grant: grant.pop("revoked_at"),
    lambda content, grant: content.pop("sha256"),
], ids=["no-limit", "later-limit", "no-issued-at", "no-revoked-at", "no-seal"])
def test_a_damaged_photo_deadline_never_becomes_unlimited(event, change):  # noqa: F811
    """單張期限變成空的，看起來和不限期限相同：整份內容和寫入時不同就算損壞，全部暫停並重新選擇期限。"""
    pickup_access.set_unlimited_intake(pickup_access.intake_version())
    code = event.take(D)
    move(pickup_data.UNLIMITED, A)
    pickup_sessions.limit(A, seen(A)[A], int(event.clock.wall) + HOUR, pickup_sessions.EVERY_TIME)
    _damage(event, change)
    assert not event.usable(event.codes[A]) and not event.usable(code)
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown([A], None)
    event.clock.go(2 * HOUR)
    assert not event.usable(event.codes[A])


@pytest.mark.parametrize("gone", [True, False])
def test_an_unfinished_extension_without_its_way_back_is_not_kept(event, writes, gone):  # noqa: F811
    writes.start((2, "before"))  # 授權檔已寫入，確認紀錄還沒有
    with pytest.raises(Crash):
        change_session(event.id, 6)
    writes.start()
    content = event.access()
    assert content["undo_terms"]
    content.pop("undo_terms") if gone else content.update(undo_terms={})
    write_access(content, sealed=False)
    event.restart()
    assert _usable(event) == [False] * 3
    event.clock.go(4 * HOUR)
    assert _usable(event) == [False] * 3 and not event.usable(event.take(D))


def test_a_revocation_missing_from_history_survives_an_older_access_file(event, writes):  # noqa: F811
    """歷史紀錄寫不進去，補記之前授權檔又退回停用之前：確認紀錄仍然記得場次已經停用。"""
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    writes.broken = {LEDGER}
    _revoke(event)
    writes.broken = set()
    config.PICKUP_ACCESS_FILE.write_bytes(old)
    event.restart()
    assert session(event.id)["revoked"] and not event.usable(event.take(D))
    event.restart()
    assert session(event.id)["revoked"] and _usable(event) == [False] * 3


def test_a_photo_known_only_by_its_code_needs_a_choice(event):  # noqa: F811
    """授權檔退回收到照片之前：它自己的期限已經不在，不能改用目前場次比較晚的期限。"""
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    code = event.take(D)
    pickup_sessions.limit(D, seen(D)[D], int(event.clock.wall) + HOUR, pickup_sessions.EVERY_TIME)
    config.PICKUP_ACCESS_FILE.write_bytes(old)
    event.restart()
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown(terms=None)
    assert open_shown([D], {"until": int(event.clock.wall) + HOUR}) == 1
    change_session(event.id, 9)
    event.clock.go(2 * HOUR)
    assert not event.usable(code)


# ── 第 2 輪審查：校時之後重新開放 ──────────────────────────────

def _expire_then_correct(event) -> int:  # noqa: F811
    """場次過期後，主機時間校正回過期之前並確認。回傳新的、比原本早的結束時間。"""
    until = session(event.id)["until"]
    event.clock.go(until - event.clock.wall + HOUR)
    assert _states(event) == ["expired"] * 3
    event.clock.adjust(-3 * HOUR)
    pickup_sessions.confirm_clock("behind", 0, pickup_clock.offset())
    assert until - HOUR > event.clock.wall
    return until - HOUR


def _reopen(event, ends_at: int, allowed=pickup_sessions.EVERY_TIME) -> int:  # noqa: F811
    return pickup_sessions.change(event.id, session(event.id)["version"], ends_at, 0, None, allowed)


def test_reopening_with_an_earlier_deadline_after_a_correction(event):  # noqa: F811
    ends_at = _expire_then_correct(event)
    with pytest.raises(pickup_access.ChangedError):
        _reopen(event, ends_at, pickup_sessions.WITHIN_SCOPE)
    assert _reopen(event, ends_at) == 3 and _states(event) == ["active"] * 3 and _usable(event) == [True] * 3
    assert _reopen(event, ends_at + HOUR // 2, pickup_sessions.WITHIN_SCOPE) == 0  # 沒有留下之後才會恢復的照片


def test_reopening_with_an_earlier_deadline_is_all_or_nothing(event, writes):  # noqa: F811
    ends_at = _expire_then_correct(event)
    for at in _crash_at_every_write(event, writes, lambda: _reopen(event, ends_at)):
        assert _states(event) in (["active"] * 3, ["expired"] * 3), at
        done = _states(event)[0] == "active"
        assert session(event.id)["expired"] is not done and event.usable(event.take(D)) is done, at


def test_time_that_passed_during_a_forward_jump_still_counts(event):  # noqa: F811
    """主機時間跳快期間，計時器也已經跨過期限：校正之後不會又能取件。"""
    until = session(event.id)["until"]
    event.clock.go(until - event.clock.wall - 2)
    event.clock.adjust(HOUR)
    event.clock.go(3, check=False)
    assert _usable(event) == [False] * 3
    event.clock.adjust(-HOUR - 6)
    assert _usable(event) == [False] * 3
    pickup_access.check_expiry()
    assert _states(event) == ["expired"] * 3


# ── 第 2 輪審查：到達當時的情況 ────────────────────────────────

def _watch(event, monkeypatch, *steps):  # noqa: F811
    """依序執行 steps；每一步之後同一個檔名又出現一次。全部出現之後才處理完。回傳收件的檔名。"""
    monkeypatch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.05)
    event.photo(D)
    taken = []

    async def on_photo(name):
        taken.append(await photo_library.receive(name, intake_gate.generation(), lambda: pickup_access.same_arrival(watcher.arrivals(name))))

    async def arrive():
        handler = watcher.PhotoHandler(on_photo, asyncio.get_running_loop(), on_arrival=pickup_access.arrival)
        await asyncio.to_thread(handler._handle_new_file, config.INCOMING_DIR / D)
        for step, again in steps:
            step()
            if again:
                await asyncio.to_thread(handler._handle_new_file, config.INCOMING_DIR / D)
        for _ in range(500):
            await asyncio.sleep(0.01)
            if len(taken) == 1 + sum(again for _, again in steps):
                break

    asyncio.run(arrive())
    assert not watcher.receiving()
    return taken[0][0]


def test_a_photo_that_arrived_late_stays_late_when_the_session_is_extended(event, monkeypatch):  # noqa: F811
    until = session(event.id)["until"]
    event.clock.go(until - event.clock.wall + 1)
    name = _watch(event, monkeypatch, (lambda: change_session(event.id, 5), False))
    assert (event.record(name)["state"], event.record(name)["reason"]) == ("held", pickup_data.LATE)
    assert _usable(event) == [True] * 3


def test_another_photo_with_the_same_name_is_paused_when_the_session_changed(event, monkeypatch):  # noqa: F811
    """分不出處理的是哪一張：不能把下一場的照片歸到上一場。"""
    name = _watch(event, monkeypatch, (lambda: open_session("下半場", 9), True))
    assert (event.record(name)["state"], event.record(name)["reason"]) == ("held", pickup_data.INTAKE_UNKNOWN)


def test_repeated_events_for_one_photo_change_nothing(event, monkeypatch):  # noqa: F811
    name = _watch(event, monkeypatch, (lambda: None, True))
    assert event.record(name)["state"] == "active" and event.record(name)["session_id"] == event.id


def test_the_page_shows_when_the_photo_arrived(event, monkeypatch):  # noqa: F811
    arrived = int(event.clock.wall)
    name = _watch(event, monkeypatch, (lambda: event.clock.go(30), False))
    assert pickup_access.photo_state(name)["received_at"] == arrived


# ── 第 2 輪審查：確認的張數 ───────────────────────────────────

def test_photos_that_arrive_during_the_question_are_asked_about_again(event):  # noqa: F811
    args = (event.id, session(event.id)["version"], int(event.clock.wall), 0)
    with pytest.raises(pickup_sessions.WouldExpireError, match="3 張") as first:
        pickup_sessions.change(*args, None, pickup_sessions.NO_CHECK)
    event.take(D)
    with pytest.raises(pickup_sessions.WouldExpireError, match="4 張") as second:
        pickup_sessions.change(*args, first.value.token, pickup_sessions.NO_CHECK)
    assert pickup_sessions.change(*args, second.value.token, pickup_sessions.NO_CHECK) == 4


def test_photos_with_their_own_limit_are_not_counted_as_unlimited(event):  # noqa: F811
    assert pickup_sessions.overview()["unlimited_photos"] == 1
    pickup_sessions.limit(OLD, seen(OLD)[OLD], int(event.clock.wall) + HOUR, pickup_sessions.EVERY_TIME)
    assert pickup_sessions.overview()["unlimited_photos"] == 0


# ── 第 3 輪審查：授權檔退回較早的副本 ───────────────────────────

def _roll_back(event, old: bytes) -> None:  # noqa: F811
    config.PICKUP_ACCESS_FILE.write_bytes(old)
    event.restart()


@pytest.mark.parametrize("also_lost", [None, GUARD])
def test_a_shorter_photo_deadline_is_not_replaced_by_the_session(event, also_lost):  # noqa: F811
    """單張期限只記在授權檔：退回縮短之前時，看起來仍然跟著場次。"""
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    pickup_sessions.limit(A, seen(A)[A], int(event.clock.wall) + HOUR // 2, pickup_sessions.NO_CHECK)
    event.clock.go(HOUR)
    assert _usable(event) == [False, True, True]
    if also_lost:
        _lose(event, also_lost)
    _roll_back(event, old)
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown(terms=None)
    change_session(event.id, 9)
    assert _usable(event) == [False] * 3 and pickup_access.photo_state(A)["pickup_until"] is None
    until = int(event.clock.wall) + HOUR
    assert open_shown([A], {"until": until}) == 1 and pickup_access.photo_state(A)["pickup_until"] == until
    move(event.id, B)  # 明確移回場次也算重新指定
    assert not pickup_access.photo_state(B)["pickup_needs_terms"] and open_shown([B], None) == 1


def test_an_unfinished_opening_still_needs_a_choice(event, writes):  # noqa: F811
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    change_session(event.id, 0.9)
    _roll_back(event, old)
    interrupted = 0
    for at in _crash_at_every_write(event, writes, lambda: open_shown([A])):
        if not event.usable(event.codes[A]):
            interrupted += 1
            with pytest.raises(pickup_access.TermsRequiredError):
                open_shown([A], None)
    assert interrupted >= 2


@pytest.mark.parametrize("next_session", [False, True])
def test_codes_of_a_revoked_session_stay_revoked_in_an_older_copy(event, writes, next_session):  # noqa: F811
    """有單張期限的也一起停用；停用的不是目前的場次時也一樣。之後正式補發的不受影響。"""
    pickup_sessions.limit(A, seen(A)[A], int(event.clock.wall) + 9 * HOUR, pickup_sessions.EVERY_TIME)
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    if next_session:
        open_session("下半場", 9)
    writes.broken = {LEDGER}
    _revoke(event)
    writes.broken = set()
    _roll_back(event, old)
    assert session(event.id)["revoked"] and _states(event) == ["revoked"] * 3
    if pickup_access.status()["openable"]:
        open_shown()
    assert _usable(event) == [False] * 3
    new = pickup_codes.reissue(A, seen(A)[A], True, {"until": int(event.clock.wall) + HOUR})["code"]
    for _ in range(2):
        event.restart()
        assert event.usable(new) and _usable(event) == [False] * 3
    assert pickup_records.read_ledger().session_ended(event.id)


def test_an_expired_session_stays_expired_in_an_older_copy(event):  # noqa: F811
    """已經記為過期，之後主機時間校正並確認過：授權檔退回過期之前，也不會又開始收件。"""
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    ends_at = _expire_then_correct(event)
    _roll_back(event, old)
    assert session(event.id)["expired"] and not event.usable(event.take(D))
    assert pickup_access.status()["openable"] == 1  # 只有原本不限期限的 OLD
    version = session(event.id)["version"]
    assert pickup_sessions.plan_change(event.id, version, ends_at, 0, None).check == pickup_sessions.EVERY_TIME
    _reopen(event, ends_at)
    event.restart()
    assert not session(event.id)["expired"] and event.usable(event.take(name_of(9)))


def test_an_older_guard_does_not_expire_a_reopened_session(event):  # noqa: F811
    event.clock.go(3 * HOUR)
    old = (event.private / GUARD).read_bytes()
    change_session(event.id, 5)
    event.take(D)  # 之後又有寫入：延長確定完成了
    (event.private / GUARD).write_bytes(old)
    event.restart()
    assert not session(event.id)["expired"]


# ── 第 3 輪審查：改名、替換與中斷 ───────────────────────────────

def test_a_renamed_camera_photo_keeps_its_session_after_a_failed_save(event, writes, monkeypatch):  # noqa: F811
    """系統改名會再產生一次事件。第一次沒有保存成功，由它重試時，仍然歸入原本的場次。"""
    monkeypatch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.01)
    camera = "IMG_0001.jpg"
    (config.INCOMING_DIR / camera).write_bytes(b"camera")
    names = []

    async def on_photo(name):
        if name == camera:
            pickup_access.set_unlimited_intake(pickup_access.intake_version())
            writes.broken = {ACCESS}
        else:
            names.append(name)
        try:
            await photo_library.receive(name, intake_gate.generation(), lambda: pickup_access.same_arrival(watcher.arrivals(name)))
        finally:
            writes.broken = set()

    async def arrive():
        handler = watcher.PhotoHandler(on_photo, asyncio.get_running_loop(), on_arrival=pickup_access.arrival)
        await handler._process_when_stable(config.INCOMING_DIR / camera, pickup_access.arrival())
        renamed = next(path for path in config.INCOMING_DIR.iterdir() if path.name.endswith("_IMG_0001.jpg"))
        assert not pickup_access.has_photo(renamed.name)
        await handler._process_when_stable(renamed, pickup_access.arrival())

    asyncio.run(arrive())
    assert event.record(names[0])["session_id"] == event.id and not pickup_arrivals.waiting()


def test_a_replaced_photo_needs_a_choice_on_hosts_with_deadlines(event):  # noqa: F811
    """不知道換掉的檔案什麼時候送達：不能用確認當下的收件方式。"""
    (config.INCOMING_DIR / A).write_bytes(b"another guest")
    pickup_access.check_photos(lambda: False)
    at = pickup_access._data.photos[pickup_access._data.by_file[A]]["changed"]["at"]
    pickup_access.set_unlimited_intake(pickup_access.intake_version())
    pickup_codes.replace_changed(A, pickup_access.revision(A))
    state = pickup_access.photo_state(A)
    assert not event.usable(state["code"]) and state["pickup_needs_terms"] and state["received_at"] == at
    assert open_shown([A], {"until": int(event.clock.wall) + HOUR}) == 1


def test_an_unfinished_opening_of_a_late_photo_is_still_late(event, writes):  # noqa: F811
    event.clock.go(3 * HOUR)
    code = event.take(D)
    change_session(event.id, 5)
    interrupted = 0
    for at in _crash_at_every_write(event, writes, lambda: open_shown([D])):
        if not event.usable(code):
            interrupted += 1
            assert pickup_access.photo_state(D)["pickup_late"] and pickup_access.status()["openable"] == 0, at
    assert interrupted >= 2


def test_the_confirmed_time_is_the_one_that_was_shown(event):  # noqa: F811
    event.clock.adjust(-2 * HOUR)
    shown = pickup_sessions.overview()["clock"]
    event.clock.go(120)  # 看著畫面、輸入密碼的時間不算改變
    event.clock.adjust(-2 * HOUR)
    with pytest.raises(pickup_access.ChangedError, match="又改變"):
        pickup_sessions.confirm_clock(shown["problem"], shown["expiring"], shown["offset"])
    assert pickup_clock.doubt() == "behind"
    event.clock.adjust(2 * HOUR)
    assert pickup_sessions.confirm_clock(shown["problem"], shown["expiring"], shown["offset"]) == 0
    assert pickup_clock.doubt() is None
