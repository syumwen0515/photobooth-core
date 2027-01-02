"""啟動或還原後，資料夾裡還讀不完整的照片：不發取件碼，和新照片一樣等它傳完；仍不完整就標成無法使用。授權的判斷不會因此放寬。"""
import asyncio
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from app import (
    app_state, backup, config, intake_gate, lifecycle, photo_library, photo_stats, pickup_access, pickup_codes, pickup_data, realtime,
    restore_flow, thumbnails, watcher,
)
from pickup_helpers import host_time, name_of, open_session, open_shown, shop  # noqa: F401 — fixture 由 pytest 依名稱取用

A, B, UPLOADING = (name_of(index) for index in range(3))
CAMERA, WHOLE = "IMG_0001.jpg", "IMG_0002.jpg"


def _jpeg(color: str = "red") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, "JPEG")
    return buffer.getvalue()


FULL = _jpeg()
PART = FULL[:len(FULL) // 2]


@pytest.fixture
def quick(monkeypatch):
    """等待時間縮短，其餘照正式流程。"""
    monkeypatch.setattr(config, "INCOMING_READ_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(config, "INTAKE_GATE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(watcher, "WATCHER_STABILITY_INTERVAL", 0.01)
    for name, value in {"_active": 0, "_closed": False, "_generation": 0}.items():
        monkeypatch.setattr(intake_gate, name, value)
    monkeypatch.setattr(watcher, "_receiving", {})
    monkeypatch.setattr(thumbnails, "schedule_prewarm", lambda name: None)
    realtime.photo_announcer.clear()


@pytest.fixture
def host(shop, quick):  # noqa: F811
    shop.restart()
    shop.codes = {A: shop.take(A)}
    return shop


def _start(host):
    """重新啟動，回傳留到之後處理的照片。"""
    host.restart()
    return photo_library.take_in_existing()


def _files():
    return sorted(path.name for path in config.INCOMING_DIR.iterdir())


def _named(ending):
    return [name for name in pickup_access.known_files() if name.endswith(ending)]


def _state(host, name):
    record = host.record(name)
    return record["state"], record["reason"]


def _leave_one_restricted(host):
    """授權檔換成較早的副本：沒有紀錄的照片可能被暫停過，要先暫停。"""
    older = config.PICKUP_ACCESS_FILE.read_bytes()
    host.take(B)
    data = pickup_access._data.copy()
    data.change_grant(data.current(B)[1], state="held", reason="restored")
    pickup_access._save_tighter(data, [], [B])
    config.PICKUP_ACCESS_FILE.write_bytes(older)


@pytest.mark.parametrize("name", [CAMERA, UPLOADING])
def test_incomplete_photo_gets_no_code_and_becomes_unusable(host, name):
    """相機檔名與系統檔名（後台上傳寫到一半）都一樣；同時放入的完整照片照常發碼。"""
    host.photo(name, PART)
    host.photo(WHOLE, FULL)
    assert _start(host) == [name]
    assert name in _files() and len(_named(f"_{WHOLE}")) == 1 and not _named(name)
    assert asyncio.run(photo_library.take_in_unfinished([name])) == []
    assert name not in _files() and name.rsplit(".", 1)[0] + config.INCOMPLETE_PHOTO_EXTENSION in _files()
    assert not _named(name) and set(pickup_codes.code_by_file) == pickup_access.known_files()
    assert _start(host) == []


def test_photo_that_finishes_after_the_restart_gets_its_code(host):
    host.photo(CAMERA, PART)
    left = _start(host)
    counted = photo_stats.summary()["totals"]["camera"]

    async def scenario():
        working = asyncio.create_task(photo_library.take_in_unfinished(left))
        await asyncio.sleep(0.02)
        host.photo(CAMERA, FULL)
        return await working

    (name,) = asyncio.run(scenario())
    assert name.endswith(f"_{CAMERA}") and (config.INCOMING_DIR / name).read_bytes() == FULL
    assert host.usable(pickup_codes.code_by_file[name]) and CAMERA not in _files()
    assert photo_stats.summary()["totals"]["camera"] == counted + 1


def test_unrecorded_photos_still_wait_for_the_admin_when_one_is_incomplete(host):
    """沒有紀錄的照片要先暫停時，不可因為有一張不完整就分兩次處理，讓後一批直接開放。"""
    _leave_one_restricted(host)
    host.photo(CAMERA, PART)
    left = _start(host)
    assert set(left) == {B, CAMERA} and not _named(B)  # 整批一起等；這時重新啟動，暫停的標記也還在
    assert pickup_access._data.hold_unrecorded and set(_start(host)) == set(left)

    async def scenario():
        working = asyncio.create_task(photo_library.take_in_unfinished(left))
        await asyncio.sleep(0.02)
        host.photo(CAMERA, FULL)
        return await working

    names = asyncio.run(scenario())
    assert len(names) == 2 and all(_state(host, name)[0] == "held" for name in names)
    assert not pickup_access._data.hold_unrecorded and _start(host) == []
    assert all(_state(host, name)[0] == "held" for name in names)


def test_waiting_goes_on_while_an_incomplete_photo_cannot_be_renamed(host, monkeypatch):
    """還被其他程式開著的檔案改不了名：不可先解除暫停，否則下次啟動會直接開放。"""
    _leave_one_restricted(host)
    host.photo(CAMERA, PART)
    left, marked = _start(host), []
    mark = photo_library._mark_incomplete
    monkeypatch.setattr(photo_library, "_mark_incomplete", lambda name, error: (marked.append(name), len(marked) > 2 and mark(name, error)))

    def check(names, **options):
        assert len(marked) == 3 and CAMERA not in _files()
        return assign(names, **options)

    assign = pickup_codes.assign_codes
    monkeypatch.setattr(pickup_codes, "assign_codes", check)
    assert asyncio.run(photo_library.take_in_unfinished(left)) == [B]
    assert _state(host, B)[0] == "held"


def test_deferred_photo_follows_the_rules_for_existing_photos(host, host_time):  # noqa: F811
    """用過期限的主機：停止期間放入的照片不能當成現在才到達，不套用現在的收件方式。"""
    open_session()
    host.photo(CAMERA, PART)
    left = _start(host)
    host.photo(CAMERA, FULL)
    (name,) = asyncio.run(photo_library.take_in_unfinished(left))
    assert _state(host, name) == ("held", pickup_data.UNSEEN) and name not in pickup_codes.code_by_file


def test_photo_sent_again_is_left_to_the_watcher(host):
    host.photo(CAMERA, PART)
    left = _start(host)
    host.photo(CAMERA, FULL)
    watcher._receiving[CAMERA] = watcher._Receiving()
    assert asyncio.run(photo_library.take_in_unfinished(left)) == []
    assert CAMERA in _files() and not _named(CAMERA)


def test_restore_in_between_leaves_the_photo_to_the_restore(host):
    host.photo(CAMERA, PART)
    left = _start(host)
    host.photo(CAMERA, FULL)

    async def scenario():
        working = asyncio.create_task(photo_library.take_in_unfinished(left))
        await asyncio.sleep(0.005)
        assert await intake_gate.close(1)
        await asyncio.sleep(0.2)
        assert not working.done() and not _named(CAMERA)
        intake_gate.reopen()
        return await working

    assert asyncio.run(scenario()) == [] and not _named(CAMERA)


def _run(scenario):
    async def main():
        await scenario()
        while lifecycle._unfinished_tasks:
            await asyncio.gather(*lifecycle._unfinished_tasks)

    asyncio.run(asyncio.wait_for(main(), 20))


def test_start_hands_over_the_unfinished_photos(host):
    """由正式的啟動流程處理，監聽也在執行。"""
    host.photo(CAMERA, PART)
    host.forget_memory()

    async def scenario():
        async with lifecycle._running():
            assert lifecycle._unfinished_tasks and not _named(CAMERA)
            await asyncio.gather(*lifecycle._unfinished_tasks)
            assert "IMG_0001.incomplete" in _files()

    _run(scenario)
    assert not _named(CAMERA)


def test_restore_hands_over_the_unfinished_photos(host, monkeypatch):
    host.photo(CAMERA, PART)
    host.photo(WHOLE, FULL)
    archive = host.root / "b.zip"
    backup.create_backup(archive, config.STORAGE_DIR)
    restore, results = backup.restore_backup, []
    monkeypatch.setattr(app_state, "maintenance_active", False)
    monkeypatch.setattr(backup, "restore_backup", lambda path, storage, **_options: restore(path, storage))
    monkeypatch.setattr(restore_flow, "_reload_state_after_restore", lambda: [])
    monkeypatch.setattr(restore_flow.auth, "init", lambda _path: None)
    monkeypatch.setattr(lifecycle, "verify_line_in_background", lambda: None)
    monkeypatch.setattr(lifecycle, "start_incoming_watcher", lambda _loop: None)
    monkeypatch.setattr(app_state.restore_jobs, "finish", lambda _pending, result: results.append(result))

    async def scenario():
        await restore_flow.run_restore(SimpleNamespace(path=archive, filename="b.zip"), b"", "admin")
        assert results[0]["state"] == "done", results
        assert lifecycle._unfinished_tasks and not _named(WHOLE) and not _named(CAMERA)

    _run(scenario)
    (whole,) = _named(f"_{WHOLE}")
    assert "IMG_0001.incomplete" in _files() and not _named(CAMERA)
    assert _state(host, whole) == ("held", "restored") and host.usable(host.codes[A])
    assert open_shown() == 1  # 由 admin 確認後開放
    assert host.usable(pickup_codes.code_by_file[whole])
