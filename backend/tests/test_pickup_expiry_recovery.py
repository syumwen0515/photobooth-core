"""過期之後每一種中斷、時間偏早與舊檔案的組合：只要磁碟上留有依據，就不會恢復取件。編號和驗收矩陣相同。"""
import json

import pytest

from app import config, pickup_access, pickup_clock, pickup_sessions, private_dir
from pickup_helpers import HOUR, Crash, Snapshot, host_time, open_shown, session, shop, writes  # noqa: F401
from test_pickup_sessions import A, ACCESS, CLOCK, GUARD, LEDGER, OLD, _states, _usable, event  # noqa: F401

EVERYTHING = {ACCESS, GUARD, LEDGER, CLOCK}


def _confirm_time():
    clock = pickup_sessions.overview()["clock"]
    if clock["problem"]:
        pickup_sessions.confirm_clock(clock["problem"], clock["expiring"], clock["offset"])


def _expire(event):  # noqa: F811
    event.clock.go(3 * HOUR)
    assert _states(event) == ["expired"] * 3


def _refused_not_written(event, writes, broken):  # noqa: F811
    """期限到了、客人被拒絕，但寫不進磁碟。最後一次保存時間是在兩小時前。"""
    event.clock.go(HOUR)
    writes.broken = broken
    event.clock.go(2 * HOUR, check=False)
    with pytest.raises(pickup_access.NotSavedError):
        pickup_access.check_expiry()
    assert _usable(event, OLD, A) == [True, False]


def _never(event, unlimited=True):  # noqa: F811
    """不能取件；時間由 admin 確認之後也一樣。unlimited：不限期限的照片應該能不能取件。"""
    assert _usable(event) == [False] * 3
    _confirm_time()
    assert _usable(event) == [False] * 3
    pickup_access.check_expiry()
    assert _usable(event) == [False] * 3 and _usable(event, OLD) == [unlimited]
    event.restart()
    assert _usable(event) == [False] * 3


@pytest.mark.parametrize("error", [0, -2 * HOUR])
def test_1_2_and_9_written_expiry_survives_restarts_and_the_clock(event, error):  # noqa: F811
    _expire(event)
    event.clock.boot(event, off=60, error=error)
    assert _states(event) == ["expired"] * 3
    _never(event)


@pytest.mark.parametrize("error", [0, -2 * HOUR])
def test_3_an_older_access_file_does_not_bring_back_expired_photos(event, error):  # noqa: F811
    older = config.PICKUP_ACCESS_FILE.read_bytes()
    _expire(event)
    config.PICKUP_ACCESS_FILE.write_bytes(older)
    event.clock.boot(event, off=60, error=error)
    _never(event, unlimited=False)  # 舊的副本不能證明任何一張的狀態：全部先暫停，等 admin 開放
    assert open_shown([OLD]) == 1 and _usable(event, OLD) == [True]
    assert not set(_states(event)) & {"active"}


def test_4_refused_but_not_written_then_restarted(event):  # noqa: F811
    event.clock.go(3 * HOUR, check=False)
    assert _usable(event) == [False] * 3
    event.clock.boot(event, off=60)
    _never(event)


@pytest.mark.parametrize("step, when", [(1, "after"), (2, "before"), (2, "after"), (3, "before"), (3, "after")])
@pytest.mark.parametrize("error", [0, -2 * HOUR])
def test_5_6_and_9_interrupted_after_the_time_was_written(event, writes, step, when, error):  # noqa: F811
    """時間紀錄已經寫入（第 1 步），之後在授權檔（第 2 步）、確認紀錄（第 3 步）前後中斷。"""
    event.clock.go(HOUR)
    event.clock.go(2 * HOUR, check=False)
    writes.start((step, when))
    with pytest.raises(Crash):
        pickup_access.check_expiry()
    assert writes.log[:step] == [CLOCK, ACCESS, GUARD][:step]
    writes.start()
    event.clock.boot(event, off=60, error=error)
    _never(event)


@pytest.mark.parametrize("broken", [{ACCESS}, {ACCESS, GUARD, LEDGER}])
@pytest.mark.parametrize("error", [0, -2 * HOUR])
def test_7_and_9_a_failing_disk_that_kept_the_time(event, writes, broken, error):  # noqa: F811
    _refused_not_written(event, writes, broken)
    event.clock.boot(event, off=60, error=error)
    assert _usable(event) == [False] * 3
    writes.broken = set()
    _never(event)


def test_7_a_disk_that_accepts_nothing_and_the_right_time(event, writes):  # noqa: F811
    _refused_not_written(event, writes, EVERYTHING)
    event.clock.boot(event, off=60)
    assert _usable(event) == [False] * 3
    writes.broken = set()
    _never(event)


def test_7_and_8_nothing_written_and_a_time_after_the_last_record(event, writes):  # noqa: F811
    """做不到的範圍：磁碟什麼都沒有寫進去，重新啟動後的時間早於期限、又晚於最後紀錄。時間追上之後照樣過期。"""
    _refused_not_written(event, writes, EVERYTHING)
    assert pickup_access.status()["unsaved"]  # 後台在這段期間持續顯示警告
    event.clock.boot(event, off=60, error=-HOUR)
    assert _usable(event) == [True] * 3 and pickup_clock.doubt() is None
    writes.broken = set()
    event.clock.go(HOUR)
    _never(event)


def test_8_the_gap_is_at_most_one_save_interval_when_the_disk_works(event):  # noqa: F811
    """最後紀錄最多比現在早一分鐘：重新啟動後的時間比它早就看得出來。"""
    for _ in range(3 * HOUR // 5 - 1):
        event.clock.go(5)
        saved = json.loads(private_dir.read_file(CLOCK, "").decode())["seen_at"]
        assert event.clock.wall - saved < config.PICKUP_CLOCK_SAVE_SECONDS
    event.clock.go(6, check=False)
    event.clock.boot(event, off=60, error=-60 - 2 * config.PICKUP_CLOCK_SAVE_SECONDS - config.PICKUP_CLOCK_TOLERANCE_SECONDS)
    assert _usable(event) == [False] * 3 and pickup_clock.doubt() == pickup_clock.BEHIND


def test_9_confirming_the_time_when_nothing_can_be_saved(event, writes):  # noqa: F811
    """過期還寫不進授權檔時，不能用確認時間換掉唯一的依據。"""
    _refused_not_written(event, writes, {ACCESS})
    event.clock.boot(event, off=60, error=-2 * HOUR)
    with pytest.raises(OSError):
        _confirm_time()
    event.restart()
    writes.broken = set()
    _never(event)


def test_9_photos_that_were_not_due_work_after_the_time_is_confirmed(event):  # noqa: F811
    """確認時間不會讓還沒到期的跟著過期。"""
    event.clock.go(HOUR)
    event.clock.boot(event, off=60, error=-HOUR)
    assert _usable(event) == [False] * 3
    _confirm_time()
    assert _usable(event) == [True] * 3 and _states(event) == ["active"] * 3


def test_10_the_whole_host_back_to_an_older_snapshot(event):  # noqa: F811
    """做不到的範圍：所有檔案和主機時間一起回到過去，本機沒有任何依據。主機時間正確時照樣拒絕。"""
    snapshot, wall = Snapshot(event), event.clock.wall
    _expire(event)
    now = event.clock.wall
    snapshot.restore()
    event.clock.wall = wall
    event.clock.boot(event)
    assert _usable(event) == [True] * 3
    event.clock.wall = now
    event.clock.boot(event)
    _never(event)
