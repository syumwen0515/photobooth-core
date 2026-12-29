"""還原備份時的取件授權：同一台主機、另一台主機、舊格式備份，以及和相機收件、發布、重置的互斥。"""
import asyncio
import json
import shutil
import threading

import pytest

from app import (
    app_state, backup, config, intake_gate, lifecycle, persistence, photo_deletion, photo_library, pickup_access, pickup_codes, private_dir,
    restore_flow, thumbnails,
)
from app.routes import reset
from pickup_helpers import Crash, name_of, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用

A, B, C, D = (name_of(index) for index in range(4))


@pytest.fixture
def host(shop):  # noqa: F811
    shop.restart()
    shop.codes = {name: shop.take(name) for name in (A, B, C)}
    shop.archive = shop.root / "b.zip"
    backup.create_backup(shop.archive, config.STORAGE_DIR)
    return shop


def _restore(shop):  # noqa: F811
    backup.restore_backup(shop.archive, config.STORAGE_DIR)
    shop.restart()


def _state(shop, name):  # noqa: F811
    record = shop.record(name)
    return record["state"], record["reason"]


def test_same_host_keeps_what_is_still_valid_and_restores_nothing_that_ended(host):
    before = host.record(A)
    pickup_codes.forget_codes([B], pickup_access.REPLACED)      # 備份之後被結束
    (config.INCOMING_DIR / C).unlink()
    pickup_codes.forget_codes([C])                              # 備份之後被刪除
    later = host.take(D)                                        # 備份之後才拍
    _restore(host)
    assert host.usable(host.codes[A]) and host.record(A)["grant_id"] == before["grant_id"]
    assert _state(host, B) == ("revoked", "history") and _state(host, C) == ("held", "restored")
    assert not any(host.usable(code) for code in (host.codes[B], host.codes[C], later))
    assert pickup_access.code_used(later) and pickup_access.code_used(host.codes[B])
    assert not (config.INCOMING_DIR / D).exists()
    assert pickup_access.intake_open()
    state = host.state()
    host.restart()
    assert host.state() == state
    # 刪除過的照片回來了：由 admin 開放後，沿用原本的取件碼；已結束的不能開放
    assert pickup_access.status()["openable"] == 1 and pickup_access.open_held(None, 1) == 1
    host.restart()
    assert host.usable(host.codes[C]) and not host.usable(host.codes[B])


def test_same_host_uses_the_current_deadline_and_state_not_the_older_one(host):
    data = pickup_access._data.copy()
    data.change_grant(data.current(A)[1], state="expired")
    data.change_grant(data.current(B)[1], state="revoked")
    data.change_grant(data.current(C)[1], until=4_000_000_000)
    pickup_access._save_tighter(data, [], [A, B])
    _restore(host)
    assert [host.record(name)["state"] for name in (A, B, C)] == ["expired", "revoked", "active"]
    assert host.record(C)["until"] == 4_000_000_000 and host.usable(host.codes[C])


def test_photo_with_the_same_name_but_other_content_is_paused(host):
    host.overwrite(A, b"replaced after the backup")
    host.check()
    pickup_access.keep_changed_photo(A, pickup_access.revision(A))
    _restore(host)
    assert _state(host, A) == ("held", "restored") and not host.usable(host.codes[A])


def test_old_photo_without_a_hash_is_compared_with_the_current_file(shop):  # noqa: F811
    shop.upgrade_from({A: "ABC234", B: "DEF567"})
    shop.restart()
    shop.archive = shop.root / "b.zip"
    backup.create_backup(shop.archive, config.STORAGE_DIR)
    shop.overwrite(B, B.encode()[::-1])  # 大小相同、內容不同，而且還沒有檢查到
    assert shop.record(A)["photo"]["sha256"] is None
    _restore(shop)
    assert shop.usable("ABC234") and not shop.usable("DEF567")
    shop.check()
    assert shop.usable("ABC234") and shop.record(A)["photo"]["mtime_ns"]


def test_backup_from_the_old_version_on_the_same_host(shop):  # noqa: F811
    """升級前的備份只有檔名與取件碼：內容和目前主機相同的照常取件，其餘先暫停。"""
    codes = {A: "ABC234", B: "DEF567"}
    shop.upgrade_from(codes)
    shop.archive = shop.root / "b.zip"
    backup.create_backup(shop.archive, config.STORAGE_DIR)
    shop.restart()
    shop.check()
    (config.INCOMING_DIR / B).unlink()
    pickup_codes.forget_codes([B])
    _restore(shop)
    assert shop.usable("ABC234") and not shop.usable("DEF567") and _state(shop, B)[0] == "held"


@pytest.mark.parametrize("fresh", [True, False])
def test_another_host_pauses_everything(host, fresh):
    """另一台主機沒有任何依據。fresh：從來沒有啟動過服務；否則已經有自己的照片。"""
    for name in ("storage", "private"):
        shutil.rmtree(host.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    own = None
    if not fresh:
        host.restart()
        own = host.take(D)
    _restore(host)
    assert {_state(host, name) for name in (A, B, C)} == {("held", "restored")}
    assert not any(host.usable(code) for code in host.codes.values())
    assert own is None or pickup_access.code_used(own)
    assert pickup_access.open_held(None, 3) == 3
    host.restart()
    assert all(host.usable(code) for code in host.codes.values())
    new = host.take(name_of(9))
    assert host.usable(new) is (not fresh)  # 沒有啟動過的主機要先由 admin 確認收件政策
    if fresh:
        pickup_access.set_unlimited_intake()
        assert host.usable(host.take(name_of(10)))


def test_limited_photo_keeps_its_deadline_on_a_host_without_that_session(host):
    host.set_session("s1", 4_000_000_000)
    later = host.take(D)
    host.archive = host.root / "limited.zip"
    backup.create_backup(host.archive, config.STORAGE_DIR)
    for name in ("storage", "private"):
        shutil.rmtree(host.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    _restore(host)
    pickup_access.open_held([D], 1)
    host.restart()
    assert host.usable(later) and host.record(D)["until"] == 4_000_000_000


def test_code_this_host_gave_to_another_photo_is_not_shared(host, monkeypatch):
    """兩台主機剛好發過同一個碼：這台主機的優先，備份裡的照片不能用這個碼開放。"""
    for name in ("storage", "private"):
        shutil.rmtree(host.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    host.restart()
    with monkeypatch.context() as patch:
        patch.setattr(pickup_codes, "_generate_code", lambda length=6: host.codes[A])
        assert host.take(D) == host.codes[A]
    _restore(host)
    assert host.record(A)["code"] is None and _state(host, A) == ("held", "restored")
    assert pickup_access.status()["without_code"] == 1 and pickup_access.status()["openable"] == 2
    pickup_access.open_held(None, 2)
    assert not host.usable(host.codes[A])


@pytest.mark.parametrize("damage", ["access", "guard", "all"])
def test_current_host_that_cannot_prove_anything_pauses_the_restored_photos(host, damage):
    if damage in ("access", "all"):
        config.PICKUP_ACCESS_FILE.write_text("{broken")
    if damage in ("guard", "all"):
        (host.private / "pickup-guard.json").unlink()
    if damage == "all":
        (host.private / "pickup-ledger.json").unlink()
    _restore(host)
    assert not any(host.usable(code) for code in host.codes.values())


def test_backup_made_by_a_newer_version_is_refused(host):
    before = {path.name: path.read_bytes() for path in config.INCOMING_DIR.iterdir()}
    access = config.PICKUP_ACCESS_FILE.read_bytes()
    config.PICKUP_ACCESS_FILE.write_text(json.dumps(json.loads(access) | {"format": 99}))
    newer = host.root / "newer.zip"
    backup.create_backup(newer, config.STORAGE_DIR)
    config.PICKUP_ACCESS_FILE.write_bytes(access)
    with pytest.raises(ValueError):
        backup.restore_backup(newer, config.STORAGE_DIR)
    assert {path.name: path.read_bytes() for path in config.INCOMING_DIR.iterdir()} == before
    assert config.PICKUP_ACCESS_FILE.read_bytes() == access


def test_first_start_after_a_restore_interrupted_at_every_write(host, writes):  # noqa: F811
    """資料已經換成備份、受保護資料夾還是舊的：這時中斷幾次，結果都一樣，而且沒有放寬。"""
    pickup_codes.forget_codes([B], pickup_access.REPLACED)
    later = host.take(D)
    backup.restore_backup(host.archive, config.STORAGE_DIR)
    for name in ("storage", "private"):
        shutil.copytree(host.root / name, host.root / "saved" / name)
    writes.start()
    host.restart()
    points = [(index, when) for index in range(1, len(writes.log) + 1) for when in ("before", "after")]
    assert writes.log[:3] == ["pickup-ledger.json", "pickup_access.json", "pickup-guard.json"]
    for point in points:
        for name in ("storage", "private"):
            shutil.rmtree(host.root / name)
            shutil.copytree(host.root / "saved" / name, host.root / name)
        writes.start(point)
        with pytest.raises(Crash):
            host.restart()
        writes.start()
        host.restart()
        assert [host.usable(code) for code in host.codes.values()] == [True, False, True], (point, writes.log)
        assert pickup_access.code_used(later)


# ── 互斥 ───────────────────────────────────────────────────

@pytest.fixture
def gate(monkeypatch):
    monkeypatch.setattr(app_state, "maintenance_active", False)
    monkeypatch.setattr(app_state, "reset_active", False)
    monkeypatch.setattr(config, "INTAKE_GATE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(intake_gate, "_active", 0)


class Slow:
    """讓一個會寫檔的函式停在執行緒裡，直到放行。"""

    def __init__(self, monkeypatch, owner, name):
        self.entered, self.go = threading.Event(), threading.Event()
        real = getattr(owner, name)

        def slow(*args, **kwargs):
            self.entered.set()
            assert self.go.wait(10)
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, slow)

    async def until_entered(self):
        assert await asyncio.get_running_loop().run_in_executor(None, self.entered.wait, 10)


def test_restore_waits_for_photos_being_published(host, gate, monkeypatch):
    slow = Slow(monkeypatch, pickup_codes, "issue_code")
    host.photo(D)

    async def scenario():
        publishing = asyncio.create_task(photo_library.publish(D))
        await slow.until_entered()
        app_state.maintenance_active = True
        waiting = asyncio.create_task(restore_flow._wait_for_intake())
        await asyncio.sleep(0.1)
        assert not waiting.done()  # 發布還沒寫完，還原不能開始換資料
        slow.go.set()
        await waiting
        assert publishing.done() or intake_gate._active == 0
        return await publishing

    code, _ = asyncio.run(scenario())
    assert host.usable(code)


def test_restore_gives_up_when_intake_does_not_finish(host, gate, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_RESTORE_DRAIN_SECONDS", 0.05)
    slow = Slow(monkeypatch, pickup_codes, "issue_code")
    host.photo(D)

    async def scenario():
        publishing = asyncio.create_task(photo_library.publish(D))
        await slow.until_entered()
        app_state.maintenance_active = True
        with pytest.raises(restore_flow.RestoreNotStartedError):
            await restore_flow._wait_for_intake()
        slow.go.set()
        await publishing

    asyncio.run(scenario())


@pytest.mark.parametrize("flag", ["maintenance_active", "reset_active"])
def test_nothing_is_written_while_data_is_being_replaced(host, gate, monkeypatch, flag):
    """相機在還原或重置期間送來照片：不改名、不發碼、不寫檔，結束後才處理。"""
    monkeypatch.setattr(thumbnails, "schedule_prewarm", lambda name: None)
    host.photo("IMG_0009.jpg", (config.INCOMING_DIR / A).read_bytes())

    async def ready(_name):
        return True

    monkeypatch.setattr(photo_library, "wait_until_readable", ready)

    async def scenario():
        setattr(app_state, flag, True)
        before = {path: path.read_bytes() for path in config.STORAGE_DIR.rglob("*") if path.is_file()}
        handling = asyncio.create_task(lifecycle._handle_watched_photo("IMG_0009.jpg"))
        host.photo(D)
        publishing = asyncio.create_task(photo_library.publish(D))
        await asyncio.sleep(0.1)
        after = {path: path.read_bytes() for path in config.STORAGE_DIR.rglob("*") if path.is_file()}
        assert after == before | {config.INCOMING_DIR / D: D.encode()}
        setattr(app_state, flag, False)
        await asyncio.wait_for(asyncio.gather(handling, publishing), 10)

    asyncio.run(scenario())
    names = [name for name in pickup_codes.code_by_file if name.endswith("IMG_0009.jpg")]
    assert len(names) == 1 and D in pickup_codes.code_by_file


def test_photo_removed_by_a_reset_while_waiting_gets_no_code(host, gate):
    async def scenario():
        host.photo(D)
        app_state.reset_active = True
        publishing = asyncio.create_task(photo_library.publish(D))
        await asyncio.sleep(0.05)
        (config.INCOMING_DIR / D).unlink()
        app_state.reset_active = False
        with pytest.raises(photo_library.PhotoGoneError):
            await publishing

    asyncio.run(scenario())
    assert not pickup_access.has_photo(D)


def test_request_that_is_cancelled_still_finishes_the_records(host, gate, monkeypatch):
    slow = Slow(monkeypatch, pickup_codes, "issue_code")
    host.photo(D)

    async def scenario():
        publishing = asyncio.create_task(photo_library.publish(D))
        await slow.until_entered()
        publishing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publishing
        assert intake_gate._active == 1  # 還原仍然要等它
        slow.go.set()
        assert await intake_gate.drained(10)

    asyncio.run(scenario())
    assert host.usable(host.record(D)["code"])


def test_reset_waits_for_intake_and_leaves_no_photo_or_code(host, gate):
    asyncio.run(reset._reset_photos_in_thread())
    assert not list(config.INCOMING_DIR.iterdir()) and not config.PICKUP_ACCESS_FILE.exists() and pickup_codes.code_by_file == {}
    host.restart()
    assert not any(host.usable(code) for code in host.codes.values())
    assert all(pickup_access.code_used(code) for code in host.codes.values())
    assert host.usable(host.take(D))


def test_many_operations_at_once_lose_nothing(host, gate):
    """同時收件、刪除與開放：全部做完之後，記憶體、授權檔與副本一致，重新啟動也相同。"""
    names = [name_of(index) for index in range(20, 60)]
    for name in names:
        host.photo(name)

    async def scenario():
        await asyncio.gather(*(photo_library.publish(name) for name in names))
        doomed = names[::2]
        for name in doomed:
            (config.INCOMING_DIR / name).unlink()
        loop = asyncio.get_running_loop()
        more = [name_of(index) for index in range(60, 80)]
        for name in more:
            host.photo(name)
        await asyncio.gather(
            *(loop.run_in_executor(None, pickup_codes.forget_codes, [name]) for name in doomed),
            *(photo_library.publish(name) for name in more), loop.run_in_executor(None, host.check))
        return set(names) - set(doomed) | set(more) | {A, B, C}

    left = asyncio.run(scenario())
    assert set(pickup_codes.code_by_file) == left == set(host.codes_file()) == {photo["file"] for photo in host.access()["photos"].values()}
    assert len(set(pickup_codes.code_by_file.values())) == len(left)
    state = host.state()
    host.restart()
    assert host.state() == state


def test_the_event_loop_never_waits_for_the_disk(host, gate, monkeypatch):
    """寫授權檔與受保護紀錄的都不是事件迴圈的執行緒，收件期間其他請求照常處理。"""
    monkeypatch.setattr(photo_deletion, "_active", 1)
    wrote, loops = [], []
    for owner, name in ((persistence, "atomic_write_text"), (private_dir, "replace_file"), (pickup_access, "_hash_file")):
        real = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda *args, _real=real, _name=name, **kwargs: (
            wrote.append((_name, threading.get_ident())), _real(*args, **kwargs))[1])
    host.photo(D)

    async def scenario():
        loops.append(threading.get_ident())
        await photo_library.publish(D)
        await photo_deletion.carry_out(photo_deletion.Deletion([A], None))
        await reset._reset_photos_in_thread()

    asyncio.run(scenario())
    assert {name for name, _ in wrote} == {"atomic_write_text", "replace_file", "_hash_file"}
    access_writes = {thread for name, thread in wrote if name != "atomic_write_text"}
    assert loops[0] not in access_writes
