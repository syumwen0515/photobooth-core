"""限時場次：到期與寬限期、延長、縮短、移動、整場停用、延遲照片，以及每個寫入點中斷、重送與同時操作。"""
import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import backup, config, pickup_access, pickup_codes, pickup_data, pickup_records, pickup_sessions
from pickup_helpers import (  # noqa: F401 — fixture 由 pytest 依名稱取用
    HOUR, UNLIMITED, Crash, Snapshot, change_session, host_time, move, name_of, open_session, open_shown, seen, session, shop,
    write_access, writes,
)

LEDGER, GUARD, CLOCK, ACCESS = config.PICKUP_LEDGER_FILE_NAME, config.PICKUP_GUARD_FILE_NAME, config.PICKUP_CLOCK_FILE_NAME, config.PICKUP_ACCESS_FILE.name
A, B, C, D, OLD = (name_of(index) for index in range(1, 6))


@pytest.fixture
def event(shop, host_time):  # noqa: F811
    """一場限時活動：A、B、C 在場次裡，OLD 是之前不限期限時收到的。"""
    shop.restart()
    shop.codes = {OLD: shop.take(OLD)}
    shop.id = open_session()
    shop.codes |= {name: shop.take(name) for name in (A, B, C)}
    shop.clock = host_time
    return shop


def _usable(event, *names):
    return [event.usable(event.codes[name]) for name in names or (A, B, C)]


def _states(event, *names):
    return [event.record(name)["state"] for name in names or (A, B, C)]


def _revoke(event):
    return pickup_sessions.revoke(event.id, session(event.id)["version"])


def _end(event):
    """已經超過取件期限（結束時間加寬限期），也寫進紀錄。"""
    event.clock.go(3 * HOUR)
    assert _states(event) == ["expired"] * 3


# ── 期限（A19、N8）─────────────────────────────────────────

def test_pickup_works_until_the_last_second_and_stops_at_the_deadline(event):
    until = session(event.id)["until"]
    assert until == event.clock.wall + 3 * HOUR
    event.clock.go(3 * HOUR - 1)
    assert _usable(event) == [True] * 3
    event.clock.go(1, check=False)
    assert _usable(event) == [False] * 3  # 還沒寫入之前就已經拒絕
    assert _states(event) == ["active"] * 3
    pickup_access.check_expiry()
    assert _states(event) == ["expired"] * 3 and _usable(event, OLD) == [True]
    assert set(event.codes_file()) == {OLD}


def test_a_photo_with_its_own_limit_ignores_the_session(event):
    pickup_sessions.limit(A, seen(A)[A], int(event.clock.wall) + HOUR, pickup_sessions.NO_CHECK)
    pickup_sessions.limit(B, seen(B)[B], int(event.clock.wall) + 9 * HOUR, pickup_sessions.EVERY_TIME)
    event.clock.go(HOUR)
    assert _usable(event) == [False, True, True]
    event.clock.go(2 * HOUR)
    assert _usable(event) == [False, True, False]
    change_session(event.id, 20)
    assert _usable(event) == [False, True, True]  # 整場延長不改變單筆期限


def test_a_host_that_never_used_sessions_keeps_the_old_format(shop, host_time):  # noqa: F811
    shop.restart()
    code = shop.take(A)
    host_time.adjust(-30 * 24 * HOUR)  # 不限期限的取件完全不看時間
    pickup_access.check_expiry()
    shop.restart()
    assert shop.usable(code) and not (shop.private / CLOCK).exists()
    assert {json.loads(path.read_bytes())["format"] for path in (config.PICKUP_ACCESS_FILE, shop.private / GUARD, shop.private / LEDGER)} == {1}


def test_requests_that_notice_the_deadline_first_wake_the_background_check(event, monkeypatch):
    woken = []
    monkeypatch.setattr(pickup_access, "_found_expired", lambda: woken.append(1))
    event.clock.go(3 * HOUR, check=False)
    assert pickup_access.locate(event.codes[A]) is None and woken
    pickup_access.check_expiry()
    woken.clear()
    assert pickup_access.locate(event.codes[A]) is None and not woken


# ── 建立場次與收件方式（A18、P1-04）─────────────────────────

def test_photos_belong_to_the_session_that_was_open_when_they_arrived(event, monkeypatch):
    """依系統收到的時間歸屬；檔名與檔案時間寫什麼都不影響。"""
    first = event.id
    event.clock.go(HOUR)
    second = open_session("下半場", hours=5, grace=24)
    late = event.take(D)  # 檔名裡的時間比第一場還早
    assert event.record(D)["session_id"] == second and event.usable(late)
    assert {event.record(name)["session_id"] for name in (A, B, C)} == {first}
    assert session(first)["until"] == event.clock.wall + 2 * HOUR  # 換場不改變原本照片的期限
    event.clock.go(2 * HOUR)
    assert _usable(event) == [False] * 3 and event.usable(late)


def test_photos_during_the_grace_period_are_still_accepted(event):
    event.clock.go(2.5 * HOUR)
    assert pickup_access.intake_open() and event.usable(event.take(D))
    assert pickup_sessions.overview()["sessions"][0]["state"] == "grace"


def test_late_photos_are_kept_but_never_opened_all_at_once(event):
    _end(event)
    late = event.take(D)
    assert not pickup_access.intake_open()
    assert (event.record(D)["state"], event.record(D)["reason"]) == ("held", "late") and (config.INCOMING_DIR / D).exists()
    status = pickup_access.status()
    assert (status["openable"], status["late"]) == (0, 1) and pickup_access.photo_state(D)["pickup_token"] is None
    change_session(event.id, 5)
    assert _usable(event) == [True] * 3 and not event.usable(late)  # 延長之後，延遲照片仍要另外處理
    with pytest.raises(pickup_access.ChangedError):
        open_shown()
    assert open_shown([D]) == 1 and event.usable(late)


@pytest.mark.parametrize("how", ["move", "limit"])
def test_late_photos_can_be_given_a_new_deadline(event, how):
    _end(event)
    late = event.take(D)
    if how == "move":
        target = open_session("第二天", hours=5)
        targets = seen(D, A)
        assert pickup_sessions.plan_move(targets, target, session(target)["version"]).check == pickup_sessions.EVERY_TIME
        assert pickup_sessions.move(targets, target, session(target)["version"], pickup_sessions.EVERY_TIME) == 2
        assert event.usable(event.codes[A])
    else:
        until = int(event.clock.wall) + HOUR
        assert pickup_sessions.plan_limit(D, seen(D)[D], until).check == pickup_sessions.EVERY_TIME
        pickup_sessions.limit(D, seen(D)[D], until, pickup_sessions.EVERY_TIME)
    assert event.usable(late)
    event.restart()
    assert event.usable(late)


def test_photos_after_a_revoked_session_are_paused(event):
    _revoke(event)
    late = event.take(D)
    assert not pickup_access.intake_open() and event.record(D)["reason"] == pickup_data.SESSION_REVOKED
    assert pickup_access.status()["openable"] == 0 and not event.usable(late)


def test_switching_back_to_unlimited_only_changes_new_photos(event):
    pickup_access.set_unlimited_intake(pickup_access.intake_version())
    new = event.take(D)
    event.clock.go(4 * HOUR)
    assert event.usable(new) and _usable(event) == [False] * 3
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.set_unlimited_intake(pickup_access.intake_version())


def test_creating_a_session_twice_with_the_same_request(event):
    request, version, ends = "a" * 32, pickup_access.intake_version(), int(event.clock.wall) + HOUR
    args = ("第二天", ends, 0, request, version, pickup_sessions.NO_CHECK)
    assert pickup_sessions.create(*args) is True
    event.restart()
    assert pickup_sessions.create(*args) is False and len(pickup_access._data.sessions) == 3
    with pytest.raises(pickup_access.ChangedError):  # 同一個代號、不同內容
        pickup_sessions.create("別場", *args[1:])
    with pytest.raises(pickup_access.ChangedError):  # 另一個分頁還停在舊的收件方式
        pickup_sessions.create("第三天", ends, 0, "b" * 32, version, pickup_sessions.EVERY_TIME)
    assert len(pickup_access._data.sessions) == 3


@pytest.mark.parametrize("hours, grace, words", [
    (0, 1, "晚於現在"), (-1, 1, "早於開始"), (24 * 366, 1, "一年後"), (1, 24 * 30 + 1, "30 天"), (1, -1, "30 天"),
])
def test_times_outside_the_allowed_range_are_refused(event, hours, grace, words):
    before = event.access()
    with pytest.raises(pickup_access.ChangedError, match=words):
        open_session("錯誤", hours, grace)
    with pytest.raises(pickup_access.ChangedError):
        pickup_sessions.limit(A, seen(A)[A], int(event.clock.wall + 400 * 24 * HOUR), pickup_sessions.EVERY_TIME)
    assert event.access() == before


def test_one_year_from_leap_day():
    leap = 1_835_440_200  # 2028-02-29 12:30 UTC
    assert time.strftime("%Y-%m-%d %H:%M", time.gmtime(pickup_access.latest_end(leap))) == "2029-02-28 12:30"


# ── 延長與縮短 ──────────────────────────────────────────────

def test_extending_an_expired_session_restores_only_what_the_deadline_ended(event):
    pickup_access.revoke(seen(B))
    pickup_sessions.limit(C, seen(C)[C], int(event.clock.wall) + HOUR, pickup_sessions.NO_CHECK)
    event.clock.go(3 * HOUR)
    version, end = session(event.id)["version"], int(event.clock.wall) + 5 * HOUR
    assert pickup_sessions.plan_change(event.id, version, end, 0, None).check == pickup_sessions.EVERY_TIME
    with pytest.raises(pickup_access.ChangedError, match="重新驗證"):
        pickup_sessions.change(event.id, version, end, 0, None, pickup_sessions.WITHIN_SCOPE)
    assert pickup_sessions.change(event.id, version, end, 0, None, pickup_sessions.EVERY_TIME) == 1
    assert _states(event) == ["active", "revoked", "expired"] and event.usable(event.codes[A])
    assert A in event.codes_file()
    new = event.take(D)
    assert event.usable(new) and event.record(D)["session_id"] == event.id  # N3：新照片使用延長後的期限


def test_shortening_shows_how_many_expire_before_it_happens(event):
    event.clock.go(HOUR)
    with pytest.raises(pickup_sessions.WouldExpireError, match="3 張"):
        change_session(event.id, 0, 0)
    assert _usable(event) == [True] * 3
    assert change_session(event.id, 0, 0, expire=True, allowed=pickup_sessions.NO_CHECK) == 3
    event.restart()
    assert _states(event) == ["expired"] * 3 and _usable(event) == [False] * 3


def test_ending_a_session_keeps_the_grace_period(event):
    event.clock.go(HOUR)
    change_session(event.id, 0, allowed=pickup_sessions.NO_CHECK)
    assert session(event.id)["until"] == event.clock.wall + HOUR and _usable(event) == [True] * 3
    event.clock.go(HOUR)
    assert _usable(event) == [False] * 3


def test_a_resent_change_is_applied_only_once(event):
    version, end = session(event.id)["version"], int(event.clock.wall) + 9 * HOUR
    pickup_sessions.change(event.id, version, end, 0, None, pickup_sessions.WITHIN_SCOPE)
    state = pickup_access._data
    pickup_sessions.change(event.id, version, end, 0, None, pickup_sessions.NO_CHECK)
    assert pickup_access._data is state
    with pytest.raises(pickup_access.ChangedError):  # 舊畫面上的另一個變更
        pickup_sessions.change(event.id, version, end + HOUR, 0, None, pickup_sessions.EVERY_TIME)


# ── 整場停用（A12、P1-03）───────────────────────────────────

def test_revoking_a_session_ends_every_photo_and_cannot_be_undone(event):
    pickup_sessions.limit(A, seen(A)[A], int(event.clock.wall) + HOUR, pickup_sessions.NO_CHECK)
    held = pickup_access._data.copy()
    held.hold(held.current(B)[1], pickup_data.RESTORED)
    pickup_access._save_tighter(held, [], [B])
    version = session(event.id)["version"]
    assert _revoke(event) == 3
    for _ in range(2):
        assert _states(event) == ["revoked"] * 3 and event.usable(event.codes[OLD])
        assert all(pickup_access.code_used(event.codes[name]) for name in (A, B, C))
        event.restart()
    assert pickup_sessions.revoke(event.id, version) == 0  # 重送
    with pytest.raises(pickup_access.ChangedError, match="整場停用"):
        change_session(event.id, 9)
    with pytest.raises(pickup_access.ChangedError, match="停用"):
        move(event.id, OLD)
    assert (config.INCOMING_DIR / A).exists()


def test_reissue_after_revoking_a_session_needs_its_own_deadline(event):
    _revoke(event)
    with pytest.raises(pickup_access.TermsRequiredError):
        pickup_codes.reissue(A, seen(A)[A], True)
    until = int(event.clock.wall) + HOUR
    new = pickup_codes.reissue(A, seen(A)[A], True, {"until": until})
    assert event.usable(new["code"]) and new["pickup_until"] == until
    second = open_session("第二天", hours=9)
    pickup_sessions.revoke(second, session(second)["version"])
    assert event.usable(new["code"])  # A12：不受之後任何整場操作影響
    event.clock.go(HOUR)
    assert not event.usable(new["code"])


# ── 移動照片 ────────────────────────────────────────────────

def test_moving_needs_verification_only_when_the_deadline_gets_looser(event):
    later = open_session("第二天", hours=30)
    version = session(later)["version"]
    assert pickup_sessions.plan_move(seen(A), later, version).check == pickup_sessions.EVERY_TIME
    assert pickup_sessions.plan_move(seen(OLD), later, version).check == pickup_sessions.NO_CHECK
    assert pickup_sessions.plan_move(seen(A, OLD), later, version).check == pickup_sessions.EVERY_TIME  # 混合時採較嚴格的
    assert pickup_sessions.plan_move(seen(A), pickup_data.UNLIMITED, 1).check == pickup_sessions.EVERY_TIME
    with pytest.raises(pickup_access.ChangedError, match="重新驗證"):
        move(later, A, OLD, allowed=pickup_sessions.NO_CHECK)
    targets = seen(A, OLD)
    assert pickup_sessions.move(targets, later, version, pickup_sessions.EVERY_TIME) == 2
    assert pickup_sessions.move(targets, later, version, pickup_sessions.NO_CHECK) == 0  # 重送
    event.restart()
    event.clock.go(5 * HOUR)
    assert _usable(event, A, B, OLD) == [True, False, True]
    event.clock.go(30 * HOUR)
    assert _usable(event, A, OLD) == [False, False]


@pytest.mark.parametrize("problem", ["revoked", "changed", "stale", "gone"])
def test_a_batch_is_refused_as_a_whole(event, problem):
    targets = seen(A, B)
    if problem == "revoked":
        pickup_access.revoke(seen(B))
        targets = seen(A, B)
    elif problem == "changed":
        event.overwrite(B, b"another guest")
        event.check()
        targets = seen(A, B)
    elif problem == "stale":
        pickup_sessions.limit(B, targets[B], int(event.clock.wall) + HOUR, pickup_sessions.NO_CHECK)
    else:
        (config.INCOMING_DIR / B).unlink()
        pickup_codes.forget_codes([B])
    before = pickup_access._data
    with pytest.raises(pickup_access.ChangedError):
        pickup_sessions.move(targets, pickup_data.UNLIMITED, 1, pickup_sessions.EVERY_TIME)
    assert pickup_access._data is before


def test_photos_paused_for_another_reason_stay_paused_after_a_move(event):
    data = pickup_access._data.copy()
    data.hold(data.current(A)[1], pickup_data.RESTORED)
    pickup_access._save_tighter(data, [], [A])
    move(open_session("第二天", 9), A)
    assert _states(event, A) == ["held"] and open_shown([A]) == 1 and _usable(event, A) == [True]


# ── 每個寫入點中斷（N2、P1-01、P1-03）────────────────────────

def _operations(event):
    """操作 → (執行, 沒有完成時是否維持原狀)。收緊的操作只要授權檔寫入就算數。"""
    wall = int(event.clock.wall)
    version = session(event.id)["version"]
    shown = pickup_access._open_token(pickup_access._data, [pickup_access._data.current(name)[1] for name in (A, B, C)])
    return {
        "create": lambda: pickup_sessions.create("第二天", wall + 9 * HOUR, 0, "c" * 32, pickup_access.intake_version(), pickup_sessions.EVERY_TIME),
        "extend": lambda: pickup_sessions.change(event.id, version, wall + 9 * HOUR, 0, None, pickup_sessions.EVERY_TIME),
        "shorten": lambda: pickup_sessions.change(event.id, version, wall + HOUR // 2, 0, None, pickup_sessions.NO_CHECK),
        "end now": lambda: pickup_sessions.change(event.id, version, wall, 0, shown, pickup_sessions.NO_CHECK),
        "revoke": lambda: pickup_sessions.revoke(event.id, version),
        "move": lambda: pickup_sessions.move(seen(A, B), pickup_data.UNLIMITED, 1, pickup_sessions.EVERY_TIME),
        "limit": lambda: pickup_sessions.limit(A, seen(A)[A], wall + 20 * HOUR, pickup_sessions.EVERY_TIME),
        "unlimited": lambda: pickup_access.set_unlimited_intake(pickup_access.intake_version()),
    }


def _terms(event):
    """中斷前後要比對的內容：每張照片的狀態、期限與場次，以及收件方式。"""
    data = pickup_access._data
    named = {key: value.get("name", key) for key, value in data.sessions.items()}  # 場次識別碼每次建立都不同
    photos = {}
    for name in (A, B, C, OLD):
        grant = data.grants[data.current(name)[1]]
        photos[name] = (grant["state"], named[grant["session_id"]], data.deadline(grant), event.usable(event.codes[name]))
    return photos, named[data.intake["session_id"]], data.intake["until"], {named[key]: value["until"] for key, value in data.sessions.items()}


@pytest.mark.parametrize("name, expired", [
    *((name, False) for name in ("create", "extend", "shorten", "end now", "revoke", "move", "limit", "unlimited")),
    *((name, True) for name in ("create", "extend", "revoke", "move", "limit", "unlimited")),  # 已過期的不能再縮短
])
def test_interrupted_at_every_write(event, writes, name, expired):  # noqa: F811
    """重新啟動後只會是變更之前或之後的完整狀態，不會只做一半；原本有效的照片不會因為延長中斷而暫停。再做一次就完成。"""
    if expired:
        _end(event)
    start, before = Snapshot(event), _terms(event)
    writes.start()
    _operations(event)[name]()
    steps, after = list(writes.log), _terms(event)
    assert after != before and ACCESS in steps
    for step in range(1, len(steps) + 1):
        for when in ("before", "after"):
            start.restore()
            writes.start()
            event.restart()
            assert _terms(event) == before
            operation = _operations(event)[name]
            writes.start((step, when))
            with pytest.raises(Crash):
                operation()
            writes.start()
            event.restart()
            assert _terms(event) in (before, after), (step, when)
            finished = GUARD in steps[:step - (when == "before")]
            if finished:
                assert _terms(event) == after, (step, when)
            elif name in ("create", "extend", "move", "limit", "unlimited"):
                assert _terms(event) == before, (step, when)
            state = event.state()
            event.restart()
            assert event.state() == state
            if _terms(event) == before:
                _operations(event)[name]()
            assert _terms(event) == after, (step, when)


@pytest.mark.parametrize("first", ["session", "limit"])
def test_first_use_interrupted_at_every_write(shop, host_time, writes, first):  # noqa: F811
    """第一次設定期限：在留下「用過限時取件」之後才寫授權檔，中斷時照片都還是原本的不限期限。"""
    shop.restart()
    code = shop.take(A)
    start = Snapshot(shop)

    def use():
        if first == "session":
            open_session()
        else:
            pickup_sessions.limit(A, seen(A)[A], int(host_time.wall) + HOUR, pickup_sessions.NO_CHECK)

    writes.start()
    use()
    steps = list(writes.log)
    assert steps[:3] == [LEDGER, CLOCK, ACCESS]
    for step in range(1, len(steps) + 1):
        for when in ("before", "after"):
            start.restore()
            writes.start()
            shop.restart()
            writes.start((step, when))
            with pytest.raises(Crash):
                use()
            writes.start()
            shop.restart()
            assert shop.usable(code), (step, when)
            used = (step, when) != (1, "before")
            assert pickup_access._data.limited is used and pickup_records.read_ledger().limited is used
            use()
            shop.restart()
            assert shop.usable(code)


@pytest.mark.parametrize("clock_back", [False, True])
def test_expiry_interrupted_at_every_write(event, writes, clock_back):  # noqa: F811
    """到期寫入在任何一點中斷、重新啟動後時間又偏早，都不會恢復取件。"""
    event.clock.go(HOUR)
    start = Snapshot(event)
    wall, timer = event.clock.wall, event.clock.timer
    event.clock.go(2 * HOUR, check=False)
    writes.start()
    pickup_access.check_expiry()
    steps = list(writes.log)
    assert steps[:2] == [CLOCK, ACCESS]  # 先記下時間，才寫授權
    for step in range(1, len(steps) + 1):
        for when in ("before", "after"):
            start.restore()
            writes.start()
            event.clock.wall, event.clock.timer = wall, timer
            event.restart()
            event.clock.go(2 * HOUR, check=False)
            assert _usable(event) == [False] * 3
            writes.start((step, when))
            with pytest.raises(Crash):
                pickup_access.check_expiry()
            writes.start()
            nothing_saved = (step, when) == (1, "before")
            event.clock.boot(event, off=60, error=-2 * HOUR if clock_back else 0)
            if not (nothing_saved and clock_back):  # 什麼都沒寫入、時間又調回：只能靠上一次保存的時間，見下一個測試
                assert _usable(event) == [False] * 3, (step, when)
            event.clock.wall = wall + 2 * HOUR + 120
            pickup_access.check_expiry()
            assert _states(event) == ["expired"] * 3


def test_the_gap_that_local_records_cannot_close(event):
    """保證範圍的邊界：上次保存時間之後斷電，重新啟動後的時間又晚於最後紀錄，本機沒有任何依據可以發現。"""
    event.clock.go(3 * HOUR - 30)          # 最後一次保存：到期前 30 秒
    event.clock.go(40, check=False)        # 到期 10 秒後斷電，還沒有寫入
    assert _usable(event) == [False] * 3
    event.clock.boot(event, off=600, error=-635)  # 時間偏早，但仍晚於最後紀錄
    assert _usable(event) == [True] * 3    # 只有這段空檔做不到；時間追上之後照樣過期
    event.clock.go(30)
    assert _states(event) == ["expired"] * 3


# ── 寫不進磁碟（N9）─────────────────────────────────────────

@pytest.mark.parametrize("broken", [{ACCESS}, {GUARD}, {LEDGER}, {ACCESS, GUARD, LEDGER, CLOCK}])
def test_disk_errors_keep_tightening_and_refuse_loosening(event, writes, broken):  # noqa: F811
    before = _terms(event)
    writes.broken = broken
    for name in ("create", "extend", "move", "limit", "unlimited"):
        if broken == {LEDGER}:
            continue  # 這些不必寫歷史紀錄
        with pytest.raises(OSError):
            _operations(event)[name]()
        assert _terms(event) == before, name
    if broken == {LEDGER}:
        assert _revoke(event) == 3  # 改和授權一起保存
    else:
        with pytest.raises(pickup_access.NotSavedError, match="整場"):
            _revoke(event)
        assert not pickup_access.saved()
        with pytest.raises(pickup_access.NotSavedError):  # 重送：還沒保存，不能說完成
            pickup_sessions.revoke(event.id, session(event.id)["version"] - 1)
    assert _states(event) == ["revoked"] * 3
    writes.broken = set()
    assert pickup_access.retry_save()
    event.restart()
    assert _states(event) == ["revoked"] * 3


def test_expiry_that_cannot_be_saved_still_refuses_and_is_retried(event, writes):  # noqa: F811
    event.clock.go(3 * HOUR, check=False)
    writes.broken = {ACCESS}
    with pytest.raises(pickup_access.NotSavedError):
        pickup_access.check_expiry()
    assert pickup_access.status()["unsaved"] and _usable(event) == [False] * 3
    writes.broken = set()
    event.clock.boot(event, off=5, error=-2 * HOUR)  # 還沒保存就重新啟動，時間又偏早：時間紀錄看得出來
    assert _usable(event) == [False] * 3 and pickup_access.status()["clock"] == "behind"
    event.clock.adjust(2 * HOUR)
    pickup_access.check_expiry()
    assert _states(event) == ["expired"] * 3


# ── 同時操作（N5、P1-03）────────────────────────────────────

def _race(*operations):
    """同時開始；回傳每一個的結果或例外。"""
    ready = threading.Barrier(len(operations))

    def run(operation):
        ready.wait()
        try:
            return operation()
        except pickup_access.ChangedError as exc:
            return exc

    with ThreadPoolExecutor(len(operations)) as pool:
        return list(pool.map(run, operations))


@pytest.mark.parametrize("attempt", range(5))
@pytest.mark.parametrize("first, second", [("extend", "revoke"), ("shorten", "extend"), ("extend", "extend"), ("create", "revoke")])
def test_two_changes_at_the_same_time(event, first, second, attempt):
    operations = _operations(event)
    results = _race(operations[first], operations[second])
    refused = [isinstance(result, Exception) for result in results]
    if (first, second) == ("create", "revoke"):
        assert refused == [False, False] or refused == [True, False]  # 先停用時，收件方式已經和畫面不同
    elif first == second:
        assert refused == [False, False] and session(event.id)["version"] == 2  # 同一個要求送了兩次
    else:
        assert sum(refused) == 1
    if second == "revoke" and not refused[1]:
        assert _states(event) == ["revoked"] * 3
    now = _terms(event)
    event.restart()
    assert _terms(event) == now


@pytest.mark.parametrize("attempt", range(5))
def test_expiry_and_extension_at_the_same_time(event, attempt):
    event.clock.go(3 * HOUR, check=False)
    version, end = session(event.id)["version"], int(event.clock.wall) + 5 * HOUR
    _, result = _race(pickup_access.check_expiry, lambda: pickup_sessions.change(event.id, version, end, 0, None, pickup_sessions.EVERY_TIME))
    if isinstance(result, Exception):  # 先寫入過期：畫面已經不同，要重新確認
        assert _states(event) == ["expired"] * 3
        change_session(event.id, 5)
    pickup_access.check_expiry()
    assert _states(event) == ["active"] * 3 and _usable(event) == [True] * 3


@pytest.mark.parametrize("operation", ["create", "revoke", "unlimited"])
def test_photos_arriving_while_the_session_changes(event, operation):
    """每張新照片剛好屬於變更之前或之後的收件方式，不會漏掉，也不會在整場停用之後還能取件。"""
    names = [name_of(index, "new") for index in range(100, 130)]
    for name in names:
        event.photo(name)
    codes = {}

    def take():
        for name in names:
            codes[name] = pickup_codes.issue_code(name).code

    _race(take, _operations(event)[operation])
    intake = pickup_access._data.intake["session_id"]
    for name in names:
        record = event.record(name)
        assert record["session_id"] in (event.id, intake)
        if operation == "revoke":
            assert record["state"] in ("revoked", "held") and not event.usable(codes[name])
        else:
            assert event.usable(codes[name])
    states = {name: event.record(name) for name in names}
    event.restart()
    assert {name: event.record(name) for name in names} == states


# ── 資料遺失矩陣（P1-02、N1）────────────────────────────────

def _lose(shop, *names):  # noqa: F811
    for name in names:
        (config.PICKUP_ACCESS_FILE if name == ACCESS else shop.private / name).unlink()


def _nothing_opens_without_a_choice(event, names):
    """單張、全部與升級確認都不會讓可能有期限的照片直接變成不限期限。"""
    status = pickup_access.status()
    for name in names:
        if token := pickup_access.photo_state(name)["pickup_token"]:
            with pytest.raises(pickup_access.TermsRequiredError):
                pickup_access.open_held([name], token)
    if status["openable"]:
        with pytest.raises(pickup_access.TermsRequiredError):
            pickup_access.open_held(None, status["open_token"])
    if status["upgrade"]:
        with pytest.raises(pickup_access.TermsRequiredError):
            pickup_access.confirm_upgrade(status["upgrade"]["token"])
    assert not any(event.usable(code) for code in event.codes.values())


@pytest.mark.parametrize("lost", [(ACCESS,), (ACCESS, GUARD), (ACCESS, GUARD, LEDGER), (ACCESS, CLOCK), (ACCESS, GUARD, LEDGER, CLOCK)], ids="+".join)
@pytest.mark.parametrize("choice", ["until", "unlimited"])
def test_lost_access_file_needs_an_explicit_deadline(event, lost, choice):
    event.codes_file()
    _lose(event, *lost)
    event.restart()
    names = [A, B, C, OLD]
    _nothing_opens_without_a_choice(event, names)
    terms = UNLIMITED if choice == "unlimited" else {"until": int(event.clock.wall) + HOUR}
    if upgrade := pickup_access.status()["upgrade"]:  # 完全沒有依據：和第一次升級看起來相同
        assert pickup_access.confirm_upgrade(upgrade["token"], terms) == 4
    else:
        assert open_shown(terms=terms) == 4
    for _ in range(2):
        assert all(event.usable(code) for code in event.codes.values())
        event.restart()
    event.clock.go(HOUR)
    assert all(event.usable(code) is (choice == "unlimited") for code in event.codes.values())


@pytest.mark.parametrize("lost", [(GUARD,), (GUARD, LEDGER), (GUARD, LEDGER, CLOCK)], ids="+".join)
def test_lost_guard_keeps_known_deadlines(event, lost):
    """授權檔還在：知道期限的保留期限，只有寫著不限期限的要重新選擇；它可能是舊的副本。"""
    _lose(event, *lost)
    event.restart()
    assert not any(event.usable(code) for code in event.codes.values()) and pickup_access.status()["needs_terms"] == 1
    assert open_shown([A], None) == 1
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown([OLD], None)
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown(terms=None)
    assert open_shown(terms=UNLIMITED) == 3
    event.clock.go(3 * HOUR)
    assert _usable(event) == [False] * 3 and _usable(event, OLD) == [True]


def test_lost_clock_file_is_rebuilt_from_known_times(event):
    event.clock.go(HOUR)
    event.take(D)
    _lose(event, CLOCK)
    event.clock.boot(event, off=60)
    assert _usable(event) == [True] * 3 and pickup_access.status()["clock"] == "rebuilt"
    event.clock.boot(event, off=60, error=-2 * HOUR)  # 早於最後一次發碼
    assert _usable(event) == [False] * 3 and pickup_access.status()["clock"] == "behind"
    event.clock.adjust(2 * HOUR)
    pickup_access.check_expiry()
    assert _usable(event) == [True] * 3 and pickup_access.status()["clock"] == "rebuilt"
    pickup_sessions.confirm_clock("rebuilt", 0)
    event.restart()
    assert pickup_access.status()["clock"] is None


def _without_new_fields(source, target):
    """PR 2 版本製作的備份：格式 1，沒有這次新增的欄位。"""
    import zipfile
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        manifest = None
        for item in old.infolist():
            content = old.read(item)
            if item.filename.endswith(ACCESS):
                access = json.loads(content)
                access.pop("limited")
                content = json.dumps(access).encode()
                import hashlib
                changed = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
            if item.filename.endswith("manifest.json"):
                manifest = (item, json.loads(content))
                continue
            new.writestr(item, content)
        record = next(value for name, value in manifest[1]["files"].items() if name.endswith(ACCESS))
        record.update(changed)
        new.writestr(manifest[0], json.dumps(manifest[1]))


def test_restoring_a_backup_without_the_new_fields(shop, host_time):  # noqa: F811
    """主機用過限時場次，還原更早、沒有期限欄位的備份：不能證明相同的照片不會變成不限期限。"""
    shop.restart()
    shop.codes = {name: shop.take(name) for name in (A, B)}
    backup.create_backup(shop.root / "new.zip", config.STORAGE_DIR)
    _without_new_fields(shop.root / "new.zip", shop.root / "old.zip")
    move(open_session(), A, B)
    (config.INCOMING_DIR / B).unlink()
    pickup_codes.forget_codes([B])
    backup.restore_backup(shop.root / "old.zip", config.STORAGE_DIR)
    shop.restart()
    assert shop.record(A)["session_id"] == pickup_access._data.intake["session_id"] and shop.usable(shop.codes[A])
    assert shop.record(B)["state"] == "held"
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown([B], None)
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown(terms=None)
    assert open_shown([B], {"until": int(host_time.wall) + HOUR}) == 1


def test_a_backup_of_a_host_with_sessions_restored_elsewhere(event):
    """另一台主機沒有這個場次：期限留在每一張照片，不限期限的要重新選擇；收件方式由 admin 指定。"""
    backup.create_backup(event.root / "b.zip", config.STORAGE_DIR)
    until = session(event.id)["until"]
    for name in ("storage", "private"):
        shutil.rmtree(event.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    backup.restore_backup(event.root / "b.zip", config.STORAGE_DIR)
    event.restart()
    assert _states(event, A, OLD) == ["held", "held"] and event.record(A)["until"] == until
    assert not pickup_access.intake_open()
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown([OLD], None)
    assert open_shown(terms=UNLIMITED) == 4
    event.clock.go(3 * HOUR)
    assert _usable(event) == [False] * 3 and _usable(event, OLD) == [True]


def test_a_backup_made_after_the_deadline_brings_the_expiry_back(event):
    _end(event)
    backup.create_backup(event.root / "b.zip", config.STORAGE_DIR)
    change_session(event.id, 5)
    assert _usable(event) == [True] * 3
    backup.restore_backup(event.root / "b.zip", config.STORAGE_DIR)
    event.restart()
    assert _states(event) == ["expired"] * 3  # 還原備份時已過期的回到過期，要再延長一次
    move(event.id, A)  # 移回場次才會跟隨整場；還原時無法確認的，還要再開放
    assert _states(event) == ["held", "expired", "expired"] and open_shown([A]) == 1
    assert _usable(event) == [True, False, False]


def test_restored_photos_that_cannot_be_proven_do_not_follow_the_session(event):
    """決策 5：保留單筆期限，不跟隨整場延長；admin 明確移回之後才跟隨。"""
    backup.create_backup(event.root / "b.zip", config.STORAGE_DIR)
    (config.INCOMING_DIR / A).unlink()
    pickup_codes.forget_codes([A])
    backup.restore_backup(event.root / "b.zip", config.STORAGE_DIR)
    event.restart()
    assert event.record(A)["until"] == session(event.id)["until"] and pickup_sessions.overview()["sessions"][0]["counts"]["own_limit"] == 1
    open_shown([A])
    change_session(event.id, 9)
    event.clock.go(3 * HOUR)
    assert _usable(event) == [False, True, True]
    move(event.id, A)
    assert _usable(event) == [True] * 3 and event.record(A)["until"] is None


def test_a_new_installation_needs_no_choice(shop, host_time):  # noqa: F811
    shop.restart()
    assert pickup_access.status()["upgrade"] is None and shop.usable(shop.take(A))
    assert pickup_access._data.limited is False


def test_reset_starts_unlimited_but_remembers_that_deadlines_were_used(event):
    for name in (A, B, C, OLD):
        (config.INCOMING_DIR / name).unlink()
    pickup_access.clear()
    for _ in range(2):
        assert pickup_access._data.sessions.keys() == {pickup_data.UNLIMITED} and pickup_access.intake_open()
        event.restart()
    event.codes = {D: event.take(D)}
    assert event.usable(event.codes[D])
    _lose(event, ACCESS)
    event.restart()
    _nothing_opens_without_a_choice(event, [D])


def test_older_copy_of_the_access_file_uses_the_earlier_deadline(event):
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    change_session(event.id, 0.5, 0)
    config.PICKUP_ACCESS_FILE.write_bytes(old)
    event.restart()
    assert _states(event) == ["held"] * 3 and session(event.id)["until"] == event.clock.wall + HOUR // 2


@pytest.mark.parametrize("changes", [
    {"undo_terms": {"intake": 5, "sessions": {}, "grants": []}}, {"limited": "yes"}, {"format": 0}, {"format": True},
])
def test_wrong_content_counts_as_damaged(event, changes):
    write_access(event.access() | changes)
    event.restart()
    assert _states(event) == ["held"] * 3 and pickup_records.read_guard().limited is True


def test_downgrade_pauses_photos_whose_clock_is_in_doubt(event):
    event.clock.adjust(-2 * HOUR)
    assert _usable(event) == [False] * 3
    assert pickup_access.downgrade_preview()["limited"] == 3
    assert pickup_access.prepare_downgrade() == 4 and event.codes_file() == {}
