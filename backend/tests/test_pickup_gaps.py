"""Phase 3 PR 3 設計文件的 G1 到 G6：限時場次開放之前就存在的缺口。

每一項在修正前（5beed9a）都會失敗；資料直接寫進授權檔，所以同一份測試在修正前後都能執行。
"""
import json
import sys
import time

import pytest

from app import config, pickup_access
from pickup_helpers import name_of, open_shown, shop  # noqa: F401 — fixture 由 pytest 依名稱取用

HOUR = 3600


@pytest.fixture
def clock(monkeypatch):
    """主機時間；計時器跟著真正經過的時間走，所以改變它就是「主機時間被調整」。"""
    class Clock:
        now = time.time()

        def set(self, at: float) -> None:
            self.now = at

    current = Clock()
    monkeypatch.setattr(time, "time", lambda: current.now)
    return current


def limited(until: int, session_id: str = "s1") -> None:
    """目前的收件方式是一個限時場次。"""
    data = pickup_access._data.copy()
    data.sessions[session_id] = {"until": until, "version": 1}
    data.intake = {"session_id": session_id, "until": until}
    pickup_access._save_looser(data, [], [])


def pass_deadline(monkeypatch, clock, seconds: int) -> None:
    """時間正常地經過：主機時間與計時器一起前進，背景檢查也執行過。"""
    clock.set(clock.now + seconds)
    if clocks := sys.modules.get("app.pickup_clock"):  # 修正前沒有這個模組，只看主機時間
        timer = clocks._timer
        monkeypatch.setattr(clocks, "_timer", lambda: timer() + seconds)
        pickup_access.check_expiry()


def test_g1_an_expired_pickup_does_not_come_back_when_the_clock_goes_back(shop, clock, monkeypatch):  # noqa: F811
    shop.restart()
    limited(int(clock.now) + HOUR)
    code = shop.take(name_of(1))
    assert pickup_access.locate(code)
    start = clock.now
    pass_deadline(monkeypatch, clock, 2 * HOUR)
    assert pickup_access.locate(code) is None and shop.record(name_of(1))["state"] == "expired"
    clock.set(start)
    assert pickup_access.locate(code) is None
    shop.restart()
    assert pickup_access.locate(code) is None and shop.record(name_of(1))["state"] == "expired"


def test_g2_rebuilt_limited_photos_never_become_unlimited_by_one_click(shop):  # noqa: F811
    shop.restart()
    limited(int(time.time()) + HOUR)
    code = shop.take(name_of(1))
    config.PICKUP_ACCESS_FILE.unlink()
    shop.restart()
    for names, token in ((None, pickup_access.status()["open_token"]), ([name_of(1)], pickup_access.photo_state(name_of(1))["pickup_token"])):
        with pytest.raises(pickup_access.ChangedError):
            pickup_access.open_held(names, token)
    assert pickup_access.locate(code) is None


def test_g3_a_late_photo_is_not_reported_as_opened(shop, clock, monkeypatch):  # noqa: F811
    shop.restart()
    limited(int(clock.now) + HOUR)
    pass_deadline(monkeypatch, clock, 2 * HOUR)
    code = shop.take(name_of(2))
    assert shop.record(name_of(2))["reason"] == "late" and pickup_access.status()["openable"] == 0
    with pytest.raises(pickup_access.ChangedError):
        open_shown()
    assert pickup_access.locate(code) is None


def test_g4_new_photos_follow_an_extended_session(shop, clock, monkeypatch):  # noqa: F811
    shop.restart()
    until = int(clock.now) + HOUR
    limited(until)
    data = pickup_access._data.copy()
    data.sessions["s1"] = {**data.sessions["s1"], "until": until + 24 * HOUR, "version": 2}
    pickup_access._save_looser(data, [], [])
    pass_deadline(monkeypatch, clock, 2 * HOUR)
    assert shop.usable(shop.take(name_of(3)))


def test_g5_an_older_version_refuses_data_that_uses_sessions(shop):  # noqa: F811
    """PR 2 版本遇到比 1 大的格式會停止取件，也不改寫檔案；沒有用過場次的資料維持格式 1，仍然可以退回。"""
    shop.restart()
    shop.take(name_of(1))
    assert shop.access()["format"] == json.loads((shop.private / config.PICKUP_GUARD_FILE_NAME).read_text())["format"] == 1
    limited(int(time.time()) + HOUR)
    assert shop.access()["format"] == json.loads((shop.private / config.PICKUP_GUARD_FILE_NAME).read_text())["format"] == 2


def test_g6_expired_codes_leave_photo_codes_json(shop, clock, monkeypatch):  # noqa: F811
    shop.restart()
    limited(int(clock.now) + HOUR)
    code = shop.take(name_of(1))
    assert code in shop.codes_file().values()
    pass_deadline(monkeypatch, clock, 2 * HOUR)
    assert code not in shop.codes_file().values()
