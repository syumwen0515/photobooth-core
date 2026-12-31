"""照片到達之後、處理完之前服務重新啟動：仍然照到達當時的場次判斷，不能確認時先暫停，不會改用重新啟動之後的收件方式。"""
import asyncio
import json

import pytest

from app import config, intake_gate, lifecycle, photo_library, pickup_access, pickup_codes, pickup_data, pickup_sessions, watcher
from pickup_helpers import HOUR, UNLIMITED, Crash, host_time, name_of, open_session, open_shown, session, shop, writes  # noqa: F401
from test_pickup_sessions import ACCESS, event  # noqa: F401

CAMERA, NEXT = "IMG_0001.jpg", "IMG_0002.jpg"
ARRIVALS = "pickup-arrivals.json"
STAGES = ("waiting", "unfinished", "renamed", "not saved")


class Camera:
    """相機照片由正式的檔案監看流程處理，在指定的階段結束服務，再重新啟動。"""

    def __init__(self, shop, monkeypatch, writes) -> None:  # noqa: F811
        self.shop, self.patch, self.writes = shop, monkeypatch, writes

    def _handler(self):
        """和 lifecycle.start_incoming_watcher() 相同的設定，只是事件由測試送出。"""
        made = []
        self.patch.setattr(lifecycle, "start_watcher", lambda folder, on_photo, loop, **hooks: made.append(watcher.PhotoHandler(on_photo, loop, **hooks)))
        self.patch.setattr(photo_library.photo_metadata, "validate_photo", lambda content: None)
        lifecycle.start_incoming_watcher(asyncio.get_running_loop())
        return made[0]

    def stop_at(self, stage, change=lambda: None, names=(CAMERA,)) -> None:
        """照片到達，接著 change（切換場次），在 stage 結束服務。change 之後重新啟動由呼叫的人執行。"""
        asyncio.run(self._stop_at(stage, change, names))
        self.writes.broken = set()

    async def _stop_at(self, stage, change, names):
        processing = stage in ("renamed", "not saved")
        self.patch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.05 if processing else 60)
        issue, handler = pickup_codes.issue_code, self._handler()
        stopped = []

        def interrupted(*args):
            stopped.append(args)
            if stage == "renamed":
                raise Crash("結束服務")
            return issue(*args)

        with self.patch.context() as patch:
            patch.setattr(pickup_codes, "issue_code", interrupted)
            for name in names:
                (config.INCOMING_DIR / name).write_bytes(name.encode())
                await asyncio.to_thread(handler._handle_new_file, config.INCOMING_DIR / name)
            for _ in range(200):
                await asyncio.sleep(0.005)
                if set(names) <= watcher.receiving() and (processing or self._noted(names)):
                    break
            await asyncio.to_thread(change)
            if stage == "unfinished":
                for name in names:
                    (config.INCOMING_DIR / name).write_bytes(b"the rest of " + name.encode())
            if stage == "not saved":
                self.writes.broken = {ACCESS}
            for _ in range(1000):
                if not processing or len(stopped) >= len(names) and not photo_library._working:
                    break
                await asyncio.sleep(0.01)
            for task in asyncio.all_tasks() - {asyncio.current_task()}:
                task.cancel()
            await asyncio.sleep(0.01)

    def _noted(self, names):
        path = config.MFA_SECRETS_DIR / ARRIVALS
        return path.exists() and all(
            json.loads(path.read_text(encoding="utf-8"))["files"].get(name, [""])[0] == pickup_access._data.intake["session_id"] for name in names)

    def record(self, name=CAMERA):
        """重新啟動後的照片；相機檔名由系統改過。"""
        found = [path.name for path in config.INCOMING_DIR.iterdir() if path.name.endswith(f"_{name}")]
        assert len(found) == 1 and pickup_access.has_photo(found[0]), found
        return found[0], self.shop.record(found[0])


@pytest.fixture
def camera(event, monkeypatch, writes):  # noqa: F811
    return Camera(event, monkeypatch, writes)


def _to_unlimited(event):  # noqa: F811
    pickup_access.set_unlimited_intake(pickup_access.intake_version())


def _to_later(event):  # noqa: F811
    open_session("下半場", 30)


def _revoked(event):  # noqa: F811
    pickup_sessions.revoke(event.id, session(event.id)["version"])
    _to_later(event)


def _expired(event):  # noqa: F811
    event.clock.go(4 * HOUR)
    assert session(event.id)["expired"]
    _to_later(event)


CHANGES = {  # A 場之後 → 能確認是 A 場的照片時應有的 (狀態, 原因)
    "B unlimited": (_to_unlimited, ("active", None)),
    "B later": (_to_later, ("active", None)),
    "A revoked": (_revoked, ("held", pickup_data.SESSION_REVOKED)),
    "A expired": (_expired, ("held", pickup_data.LATE)),
}


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("name", CHANGES)
def test_a_photo_in_progress_keeps_its_session_after_a_restart(camera, event, name, stage):  # noqa: F811
    change, expected = CHANGES[name]
    camera.stop_at(stage, lambda: change(event))
    event.restart()
    _, record = camera.record()
    now = pickup_access._data.intake["session_id"]
    assert record["session_id"] != now and not (record["state"] == "active" and record["session_id"] != event.id)
    if stage == "unfinished":  # 重新啟動前檔案還在寫：不能確認是不是同一張
        assert (record["state"], record["reason"], record["session_id"]) == ("held", "restarted", None)
    else:
        assert (record["state"], record["reason"], record["session_id"]) == (*expected, event.id)
    assert event.usable(record["code"]) is (record["state"] == "active")


@pytest.mark.parametrize("stage", ["waiting", "renamed"])
@pytest.mark.parametrize("content", [None, "", "{", '{"format": 2, "files": {}}', '{"format": 1, "files": {"x": [1]}}'])
def test_lost_or_damaged_arrivals_pause_the_photo(camera, event, stage, content):  # noqa: F811
    camera.stop_at(stage, lambda: _to_unlimited(event))
    path = event.private / ARRIVALS
    path.unlink() if content is None else path.write_text(content, encoding="utf-8")
    event.restart()
    name, record = camera.record()
    assert (record["state"], record["reason"], record["session_id"]) == ("held", "unseen", None)
    with pytest.raises(pickup_access.TermsRequiredError):
        open_shown([name], None)
    assert open_shown([name], {"until": int(event.clock.wall) + HOUR}) == 1 and event.usable(record["code"])


@pytest.mark.parametrize("stage", ["waiting", "renamed"])
def test_another_photo_with_the_same_name_does_not_use_the_record(camera, event, stage):  # noqa: F811
    """服務停止期間換成另一張：大小與修改時間相同也看得出來。"""
    camera.stop_at(stage, lambda: _to_unlimited(event))
    path = next(path for path in config.INCOMING_DIR.iterdir() if path.name.endswith(CAMERA))
    event.swap_quietly(path.name, b"x" * path.stat().st_size)
    event.restart()
    _, record = camera.record()
    assert (record["state"], record["reason"], record["session_id"]) == ("held", "restarted", None)


def test_a_disk_without_a_change_time_proves_nothing(camera, event, monkeypatch):  # noqa: F811
    """exFAT 等磁碟：同大小、同修改時間的替換看不出來，不能確認是同一個檔案。"""
    camera.stop_at("waiting", lambda: _to_unlimited(event))
    monkeypatch.setattr(pickup_access, "_change_time", False)
    event.restart()
    assert (camera.record()[1]["state"], camera.record()[1]["reason"]) == ("held", "restarted")


def test_the_same_name_after_the_first_photo_was_received(camera, event, monkeypatch):  # noqa: F811
    """相機重複使用檔名：前一張已經收好，第二張在 B 場到達。"""
    async def first():
        monkeypatch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.01)
        handler = camera._handler()
        (config.INCOMING_DIR / CAMERA).write_bytes(b"first")
        await handler._process_when_stable(config.INCOMING_DIR / CAMERA, pickup_access.arrival())

    asyncio.run(first())
    old, record = camera.record()
    assert (record["state"], record["session_id"]) == ("active", event.id)
    _to_later(event)
    later, before = pickup_access._data.intake["session_id"], pickup_access.known_files()
    camera.stop_at("waiting", lambda: _to_unlimited(event))
    event.restart()
    new, = {path.name for path in config.INCOMING_DIR.iterdir()} - before
    assert event.record(new)["session_id"] == later and event.record(old)["session_id"] == event.id


def test_a_photo_that_was_given_up_does_not_affect_the_next_one(camera, event, monkeypatch):  # noqa: F811
    """前一張同名照片到達後又消失：下一張在 B 場到達，屬於 B 場。"""
    monkeypatch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.01)

    async def arrive(present):
        handler, path = camera._handler(), config.INCOMING_DIR / CAMERA
        path.write_bytes(b"photo")
        arrived = pickup_access.arrival()
        pickup_access.note_arrival(CAMERA, arrived)
        if not present:
            path.unlink()
        await handler._process_when_stable(path, arrived)

    asyncio.run(arrive(False))
    _to_later(event)
    asyncio.run(arrive(True))
    assert camera.record()[1]["session_id"] == pickup_access._data.intake["session_id"]


def test_several_photos_and_one_added_while_stopped(camera, event):  # noqa: F811
    camera.stop_at("waiting", lambda: _to_unlimited(event), (CAMERA, NEXT, "IMG_0003.jpg"))
    (config.INCOMING_DIR / NEXT).write_bytes(b"still being written")
    event.photo("IMG_0004.jpg")
    event.photo(name_of(9))  # 像是系統的檔名也一樣
    event.restart()
    assert [(camera.record(name)[1]["session_id"], camera.record(name)[1]["reason"]) for name in (CAMERA, NEXT, "IMG_0003.jpg", "IMG_0004.jpg")] == [
        (event.id, None), (None, "restarted"), (event.id, None), (None, "unseen")]
    assert event.record(name_of(9))["reason"] == "unseen"
    assert pickup_access.status()["openable"] == 3
    with pytest.raises(pickup_access.TermsRequiredError):  # 不能沒有選擇期限就全部開放
        open_shown(None, None)


def test_restarting_twice_changes_nothing(camera, event):  # noqa: F811
    camera.stop_at("renamed", lambda: _to_unlimited(event))
    event.restart()
    first = event.state()
    event.restart()
    assert event.state() == first and camera.record()[1]["session_id"] == event.id


def test_arrivals_that_cannot_be_saved_do_not_stop_intake(camera, event, writes, monkeypatch):  # noqa: F811
    writes.broken = {ARRIVALS}

    async def arrive():
        monkeypatch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.01)
        handler = camera._handler()
        (config.INCOMING_DIR / CAMERA).write_bytes(b"photo")
        await handler._process_when_stable(config.INCOMING_DIR / CAMERA, pickup_access.arrival())

    asyncio.run(arrive())
    assert event.usable(camera.record()[1]["code"])


def test_publishing_again_without_an_arrival_uses_the_record(event):  # noqa: F811
    """沒有帶著到達時間的再次發布，也不會改用現在的收件方式。"""
    name = name_of(9)
    event.photo(name)
    pickup_access.note_arrival(name, pickup_access.arrival())
    _to_unlimited(event)
    asyncio.run(photo_library.publish(name))
    assert event.record(name)["session_id"] == event.id


def test_a_photo_from_before_the_first_session(shop, host_time, monkeypatch, writes):  # noqa: F811
    """到達時還沒有用過期限，處理期間建立了第一個場次：沒有紀錄，重新啟動後不套用新場次。"""
    shop.restart()
    camera = Camera(shop, monkeypatch, writes)
    monkeypatch.setattr(camera, "_noted", lambda names: True)
    camera.stop_at("waiting", open_session)
    shop.restart()
    assert (camera.record()[1]["state"], camera.record()[1]["session_id"]) == ("held", None)


@pytest.mark.parametrize("stage", STAGES)
def test_hosts_that_never_used_deadlines_work_as_before(shop, host_time, monkeypatch, writes, stage):  # noqa: F811
    """包含剛由舊版升級的：重新啟動後直接可以取件，不多寫檔案，也不必確認。"""
    shop.upgraded_from({name_of(1): "AAAAAA"})
    camera = Camera(shop, monkeypatch, writes)
    monkeypatch.setattr(camera, "_noted", lambda names: True)
    camera.stop_at(stage)
    shop.photo(NEXT)
    shop.restart()
    for name in (CAMERA, NEXT):
        record = camera.record(name)[1]
        assert (record["state"], record["session_id"]) == ("active", "unlimited") and shop.usable(record["code"])
    assert not (shop.private / ARRIVALS).exists() and shop.access()["format"] == 1 and shop.usable("AAAAAA")


def test_arrivals_hold_no_codes(camera, event):  # noqa: F811
    camera.stop_at("renamed")
    content = json.loads((event.private / ARRIVALS).read_text(encoding="utf-8"))
    (name, entry), = content["files"].items()
    assert name.endswith(f"_{CAMERA}") and entry[:2] == [event.id, False] and len(entry[3]) == 3
    assert not any(code in json.dumps(content) for code in event.codes.values())


def test_a_restore_keeps_the_arrivals_in_memory(event):  # noqa: F811
    """還原備份不會重新啟動服務：處理中的照片仍然知道原本的場次。"""
    event.photo("IMG_0009.jpg")
    pickup_access.note_arrival("IMG_0009.jpg", pickup_access.arrival())
    _to_unlimited(event)
    pickup_codes.load_photo_codes()
    photo_library.take_in_existing()
    name = next(name for name in pickup_access.known_files() if name.endswith("_IMG_0009.jpg"))
    assert event.record(name)["session_id"] == event.id and not intake_gate.closed()
