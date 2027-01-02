"""啟動或還原後，資料夾裡還讀不完整的照片：不發取件碼，和新照片一樣等它傳完；仍不完整就標成無法使用。授權的判斷不會因此放寬。"""
import asyncio
import hashlib
import io
import os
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


def _before(monkeypatch, owner, name, *changes):
    """第 N 次呼叫這個函式之前先執行 changes[N]：在固定的時間點改變檔案。"""
    real, left = getattr(owner, name), list(changes)

    def call(*args, **options):
        if left:
            left.pop(0)()
        return real(*args, **options)

    monkeypatch.setattr(owner, name, call)
    return left


def _quietly(path, content):
    """換掉內容，但大小與修改時間都和原來相同。"""
    before = path.stat()
    assert len(content) == before.st_size
    path.write_bytes(content)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


@pytest.mark.parametrize("content", [FULL, PART])
def test_no_code_while_the_file_is_not_stable(host, monkeypatch, content):
    """穩定檢查失敗或逾時：即使當下讀得完整也不發碼、不標成無法使用，繼續等到寫入完成。"""
    host.photo(CAMERA, PART)
    left, checks = _start(host), []
    host.photo(CAMERA, content)

    async def stable(path):
        checks.append(path.name)
        assert _files().count(CAMERA) == 1 and not _named(CAMERA)
        if len(checks) < 4:
            return False
        path.write_bytes(FULL)
        return True

    monkeypatch.setattr(watcher, "_wait_for_stable_file", stable)
    (name,) = asyncio.run(photo_library.take_in_unfinished(left))
    assert checks == [CAMERA] * 4 and host.usable(pickup_codes.code_by_file[name])


def test_upload_that_pauses_is_not_marked_unusable_while_it_still_grows(host, monkeypatch):
    """每次停頓都久到看起來穩定，但兩次讀取之間仍然有新內容：不可標成無法使用。"""
    host.photo(CAMERA, PART)
    left, path = _start(host), config.INCOMING_DIR / CAMERA
    steps = [lambda size=size: path.write_bytes(FULL[:size]) for size in range(len(PART) + 1, len(PART) + 9)]
    _before(monkeypatch, photo_library, "_verify", *steps, lambda: path.write_bytes(FULL))
    monkeypatch.setattr(config, "INCOMING_READ_ATTEMPTS", 3)
    (name,) = asyncio.run(photo_library.take_in_unfinished(left))
    assert (config.INCOMING_DIR / name).read_bytes() == FULL and not any(file.endswith(".incomplete") for file in _files())


@pytest.mark.parametrize("reliable", [True, False])
def test_photo_changed_after_it_was_checked_is_checked_again(host, monkeypatch, reliable):
    """等待期間內容變了（大小與修改時間都沒變）：不沿用先前的結果；同一批沒有變的照常發碼。"""
    monkeypatch.setattr(pickup_access, "_change_time", reliable)
    host.photo(CAMERA, PART)
    host.photo(WHOLE, PART)
    left = _start(host)
    host.photo(CAMERA, FULL)
    host.photo(WHOLE, FULL)
    seen = []

    def check():
        seen.append(len(_named(f"_{WHOLE}")))
        assert not _named(f"_{CAMERA}")
        host.photo(CAMERA, FULL)

    _before(monkeypatch, photo_library, "_issue_existing", lambda: _quietly(config.INCOMING_DIR / CAMERA, DAMAGED), check)
    names = asyncio.run(photo_library.take_in_unfinished(left))
    assert seen == [1] and len(names) == 1 and "IMG_0001.incomplete" in _files()  # 一直不完整，第二次沒有進入發碼


def test_one_changed_photo_keeps_the_whole_held_batch_waiting(host, monkeypatch):
    """還原後要先暫停的整批：有一張在等待期間變過，就一張都不發，標記也還在；確認新內容之後仍然全部暫停。"""
    _leave_one_restricted(host)
    host.photo(CAMERA, PART)
    left, other = _start(host), _jpeg("blue")
    host.photo(CAMERA, FULL)
    rounds = []

    def second():
        rounds.append(1)
        assert not _named(B) and not _named(CAMERA) and CAMERA in _files() and pickup_access._data.hold_unrecorded

    _before(monkeypatch, photo_library, "_issue_existing", lambda: host.photo(CAMERA, other), second)
    names = asyncio.run(photo_library.take_in_unfinished(left))
    assert rounds == [1] and len(names) == 2 and all(_state(host, name)[0] == "held" for name in names)
    (camera,) = _named(f"_{CAMERA}")
    assert (config.INCOMING_DIR / camera).read_bytes() == other


def test_photo_that_changes_during_the_start_is_left_for_later(host, monkeypatch):
    host.photo(CAMERA, FULL)
    host.photo(WHOLE, FULL)
    host.forget_memory()
    pickup_access.before_private_dir()
    photo_library.pickup_codes.load_photo_codes()
    _before(monkeypatch, photo_library, "_issue_existing", lambda: host.photo(CAMERA, PART))
    assert photo_library.take_in_existing() == [CAMERA]
    assert len(_named(f"_{WHOLE}")) == 1 and not _named(CAMERA)


DAMAGED = PART + bytes(len(FULL) - len(PART))  # 大小和完整的照片相同


def _renamed(name=CAMERA):
    (path,) = config.INCOMING_DIR.glob(f"*_{name}")
    return path


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("content, kept", [(DAMAGED, False), (_jpeg("blue") + b"longer", True)])
def test_change_after_the_rename_is_seen_before_the_code(host, monkeypatch, content, kept):
    """改名之後、發碼之前被改寫（大小與修改時間可能都沒變）：不完整就沒有取件碼；是完整的另一份時，授權記的就是那一份。"""
    host.photo(CAMERA, PART)
    left = _start(host)
    host.photo(CAMERA, FULL)
    _before(monkeypatch, photo_library, "_proof", lambda: _quietly(_renamed(), content) if not kept else _renamed().write_bytes(content))
    names = asyncio.run(photo_library.take_in_unfinished(left))
    assert len(names) == kept and set(pickup_codes.code_by_file) == {A, *names}
    for name in names:
        assert host.usable(pickup_codes.code_by_file[name]) and host.record(name)["photo"]["sha256"] == _sha256(_renamed())
    assert any(file.endswith("_IMG_0001.incomplete") for file in _files()) != kept


def test_code_is_never_usable_before_the_content_is_proven(host, monkeypatch):
    """服務中發碼：授權一建立就已經記著確認過的雜湊；這時檔案又變了（大小與修改時間相同），取件碼一次都不能用，換回來才恢復。"""
    host.photo(CAMERA, PART)
    left, proven = _start(host), hashlib.sha256(FULL).hexdigest()
    host.photo(CAMERA, FULL)
    project, usable = pickup_access._project, []

    def projected(removed, added):  # 取件碼對外可以查到之前的最後一步
        usable.extend(pickup_access.locate(code) for code in added.values())
        assert all(host.record(name)["photo"]["sha256"] == proven for name in added)
        project(removed, added)

    monkeypatch.setattr(pickup_access, "_project", projected)
    _before(monkeypatch, pickup_access, "issue", lambda: _quietly(_renamed(), DAMAGED))
    (name,) = asyncio.run(photo_library.take_in_unfinished(left))
    code = pickup_codes.code_by_file[name]
    assert usable == [None] and not host.usable(code)
    _quietly(_renamed(), FULL)
    assert not host.usable(code)
    pickup_access.check_now(code)
    assert host.usable(code)


def test_damaged_photo_that_cannot_be_renamed_never_becomes_usable(host, monkeypatch):
    host.photo(CAMERA, PART)
    left = _start(host)
    host.photo(CAMERA, FULL)
    _before(monkeypatch, photo_library, "_proof", lambda: _quietly(_renamed(), DAMAGED))
    monkeypatch.setattr(photo_library, "_mark_incomplete", lambda name, error: None)
    (name,) = asyncio.run(photo_library.take_in_unfinished(left))
    code = pickup_codes.code_by_file[name]
    assert not host.usable(code)
    pickup_access.check_now(code)
    assert not host.usable(code) and _state(host, name)[0] == "active" and pickup_access.photo_state(name)["pickup"] == "changed"


def _load(host):
    """重新啟動到補發取件碼之前。"""
    host.forget_memory()
    pickup_access.before_private_dir()
    pickup_codes.load_photo_codes()


@pytest.mark.parametrize("held", [False, True])
def test_batch_is_checked_by_content_not_by_size_and_time(host, monkeypatch, held):
    """啟動時與要先暫停的整批只寫入一次：發碼的同時被改寫成大小與修改時間相同的損壞檔，也要看得出來。"""
    if held:
        _leave_one_restricted(host)
    host.photo(CAMERA, FULL)
    _load(host)
    _before(monkeypatch, pickup_access, "issue", lambda: _quietly(_renamed(), DAMAGED))
    assert photo_library.take_in_existing() == []
    assert not _named(f"_{CAMERA}") and any(file.endswith("_IMG_0001.incomplete") for file in _files())
    assert not held or _state(host, B)[0] == "held"


@pytest.mark.parametrize("damaged", [False, True])
def test_start_goes_on_when_a_photo_cannot_be_read_for_a_moment(host, monkeypatch, damaged):
    """發碼時讀不到照片不可擋住啟動；之後補核對，內容相同才保留取件碼。"""
    host.photo(CAMERA, FULL)
    _load(host)
    real, failed = pickup_access._hash_file, []

    def once(path):
        if not failed:
            failed.append(path)
            if damaged:
                _quietly(path, DAMAGED)
            raise PermissionError(13, "in use")
        return real(path)

    monkeypatch.setattr(pickup_access, "_hash_file", once)
    assert photo_library.take_in_existing() == [] and failed
    assert len(_named(f"_{CAMERA}")) == (not damaged)
    assert all(host.usable(pickup_codes.code_by_file[name]) for name in _named(f"_{CAMERA}"))


def test_photo_sent_again_after_it_was_checked_is_left_to_the_watcher(host, monkeypatch):
    """已經確認過、還在等發碼時，同名的新照片到達：舊的結果不可用在新照片上。"""
    host.photo(CAMERA, PART)
    left = _start(host)
    host.photo(CAMERA, FULL)

    async def stable(path):
        return True

    verify = photo_library._verify

    def check(name):
        result = verify(name)
        host.photo(CAMERA, _jpeg("blue"))
        watcher._receiving[CAMERA] = watcher._Receiving()
        return result

    monkeypatch.setattr(watcher, "_wait_for_stable_file", stable)
    monkeypatch.setattr(photo_library, "_verify", check)
    assert asyncio.run(photo_library.take_in_unfinished(left)) == []
    assert CAMERA in _files() and not _named(CAMERA)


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
