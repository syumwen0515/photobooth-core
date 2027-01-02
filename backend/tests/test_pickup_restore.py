"""還原備份時的取件授權：同一台主機、另一台主機、舊格式備份，以及和相機收件、發布、重置的互斥。"""
import asyncio
import contextlib
import io
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image

from app import (
    app_state, backup, config, intake_gate, lifecycle, persistence, photo_deletion, photo_library, pickup_access, pickup_codes, pickup_records,
    restore_flow, thumbnails,
)
from app.routes import reset, selfie
from pickup_helpers import Crash, Snapshot, name_of, open_shown, photo_of, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用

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
    assert pickup_access.status()["openable"] == 1 and open_shown() == 1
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
    shop.upgraded_from({A: "ABC234", B: "DEF567"})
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
    shop.confirm_upgrade()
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
    assert open_shown() == 3
    host.restart()
    assert all(host.usable(code) for code in host.codes.values())
    new = host.take(name_of(9))
    assert host.usable(new) is (not fresh)  # 沒有啟動過的主機要先由 admin 確認收件政策
    if fresh:
        pickup_access.set_unlimited_intake(pickup_access.intake_version())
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
    open_shown([D])
    host.restart()
    assert host.usable(later) and host.record(D)["until"] == 4_000_000_000


def test_photo_replaced_right_after_a_restore_is_paused_at_once(host):
    """背景還沒檢查之前就被換成大小相同的照片。"""
    _restore(host)
    assert host.usable(host.codes[A])
    host.overwrite(A, b"X" * (config.INCOMING_DIR / A).stat().st_size)
    assert not host.usable(host.codes[A])


def test_deletion_interrupted_before_any_record_is_not_undone_by_a_restore(host):
    (config.INCOMING_DIR / A).unlink()  # 檔案已經刪除，還沒記下來程序就結束
    host.restart()
    _restore(host)
    assert _state(host, A) == ("held", "restored") and not host.usable(host.codes[A]) and host.usable(host.codes[B])
    open_shown([A])
    assert host.usable(host.codes[A])


def test_state_and_deadline_survive_when_the_current_file_is_missing(host):
    data = pickup_access._data.copy()
    data.change_grant(data.current(A)[1], state="expired")
    data.change_grant(data.current(B)[1], until=4_000_000_000)
    pickup_access._save_tighter(data, [], [A])
    for name in (A, B):
        (config.INCOMING_DIR / name).unlink()
    _restore(host)
    assert host.record(A)["state"] == "expired" and _state(host, B) == ("held", "restored") and host.record(B)["until"] == 4_000_000_000
    assert pickup_access.photo_state(A)["pickup_token"] is None


def test_going_back_to_an_older_backup_then_a_newer_one_does_not_reopen(host):
    """較新的備份裡已經改變過的授權，不能因為目前主機退回較早的狀態就當成沒有發生。"""
    older, newer = host.archive, host.root / "newer.zip"
    data = pickup_access._data.copy()
    data.change_grant(data.current(A)[1], state="held", reason="history")
    data.change_grant(data.current(B)[1], until=1)
    data.change_grant(data.current(C)[1], state="revoked")
    pickup_access._save_tighter(data, [], [A, B, C])
    backup.create_backup(newer, config.STORAGE_DIR)
    data = pickup_access._data.copy()  # 目前主機的授權退回較早、版本較小的狀態
    for name in (A, B, C):
        data.grants[data.current(name)[1]].update(state="active", reason=None, until=None, version=1)
    pickup_access._save_looser(data, [], [])
    host.archive = newer
    _restore(host)
    assert not any(host.usable(code) for code in host.codes.values())
    assert [host.record(name)["state"] for name in (A, B, C)] == ["held", "held", "revoked"] and host.record(B)["until"] == 1
    assert older.exists() and host.record(A)["version"] > 2


@pytest.mark.parametrize("noticed", [True, False])
def test_photo_already_replaced_when_the_backup_was_made_still_needs_its_own_confirmation(host, noticed):
    """備份裡的檔案和授權對不起來：還原不能把它變成一般的暫停，讓「全部開放」一起放行。"""
    host.overwrite(A, b"another guest")
    if noticed:
        host.check()
    archive = host.root / "changed.zip"
    backup.create_backup(archive, config.STORAGE_DIR)
    for name in ("storage", "private"):
        shutil.rmtree(host.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    host.archive = archive
    _restore(host)
    assert pickup_access.photo_state(A)["pickup"] == "changed" and open_shown() == 2 and not host.usable(host.codes[A])
    host.check()
    pickup_access.keep_changed_photo(A, pickup_access.revision(A))
    assert open_shown([A]) == 1 and host.usable(host.codes[A])


def test_code_already_reissued_for_the_same_name_is_not_shared(host):
    """目前主機上同一個檔名、同一個碼，但已經是另一筆授權（另一張照片）。"""
    data = pickup_access._data.copy()
    photo_id, grant_id = data.current(A)
    photo, grant = data.photos[photo_id], data.grants[grant_id]
    data.drop_photos([photo_id])
    data.add({**photo, "sha256": "0" * 64}, {**grant, "photo_id": "other"}, "other-grant")
    pickup_access._save_tighter(data, [], [])
    _restore(host)
    assert host.record(A)["code"] is None and not host.usable(host.codes[A])


def test_old_photo_without_a_hash_that_was_replaced_before_the_backup_needs_its_own_confirmation(shop):  # noqa: F811
    shop.upgraded_from({A: "ABC234", B: "DEF567"})
    shop.overwrite(A, b"another guest, another size")
    shop.archive = shop.root / "b.zip"
    backup.create_backup(shop.archive, config.STORAGE_DIR)
    for name in ("storage", "private"):
        shutil.rmtree(shop.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    _restore(shop)
    assert pickup_access.photo_state(A)["pickup"] == "changed" and open_shown() == 1
    assert shop.usable("DEF567") and not shop.usable("ABC234")


@pytest.mark.parametrize("same", [True, False])
def test_old_format_backup_with_the_same_name_and_code_needs_the_same_content(shop, same):  # noqa: F811
    """舊格式沒有識別碼：同名同碼不代表同一位客人，內容相同才能沿用取件碼。"""
    shop.upgrade_from({A: "ABC234"})
    if not same:
        shop.photo(A, b"another guest")
    shop.archive = shop.root / "old.zip"
    backup.create_backup(shop.archive, config.STORAGE_DIR)
    shop.photo(A)
    shop.restart()
    shop.confirm_upgrade()
    shop.check()
    (config.INCOMING_DIR / A).unlink()  # 目前主機的檔案不在：不能直接沿用有效的授權
    _restore(shop)
    open_shown() if pickup_access.status()["openable"] else None
    assert shop.usable("ABC234") is same and (shop.record(A)["code"] == "ABC234") is same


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
    open_shown()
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
    before = Snapshot(host)
    writes.start()
    host.restart()
    points = [(index, when) for index in range(1, len(writes.log) + 1) for when in ("before", "after")]
    assert writes.log[:3] == ["pickup-ledger.json", "pickup_access.json", "pickup-guard.json"]
    for point in points:
        before.restore()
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
    monkeypatch.setattr(intake_gate, "_closed", False)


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


def test_nothing_is_written_while_data_is_being_replaced(host, gate, monkeypatch):
    """相機在還原或重置期間送來照片：不改名、不發碼、不寫檔，結束後才處理。"""
    monkeypatch.setattr(thumbnails, "schedule_prewarm", lambda name: None)
    host.photo("IMG_0009.jpg", (config.INCOMING_DIR / A).read_bytes())

    async def ready(_name):
        return True

    monkeypatch.setattr(photo_library, "wait_until_readable", ready)

    async def scenario():
        assert await intake_gate.close(1)
        before = {path: path.read_bytes() for path in config.STORAGE_DIR.rglob("*") if path.is_file()}
        handling = asyncio.create_task(lifecycle._handle_watched_photo("IMG_0009.jpg"))
        host.photo(D)
        publishing = asyncio.create_task(photo_library.publish(D))
        await asyncio.sleep(0.1)
        after = {path: path.read_bytes() for path in config.STORAGE_DIR.rglob("*") if path.is_file()}
        assert after == before | {config.INCOMING_DIR / D: photo_of(D.encode())}
        intake_gate.reopen()
        await asyncio.wait_for(asyncio.gather(handling, publishing), 10)

    asyncio.run(scenario())
    names = [name for name in pickup_codes.code_by_file if name.endswith("IMG_0009.jpg")]
    assert len(names) == 1 and D in pickup_codes.code_by_file


def test_camera_photo_removed_while_waiting_gets_no_code(host, gate):
    async def scenario():
        host.photo(D)
        assert await intake_gate.close(1)
        receiving = asyncio.create_task(photo_library.receive(D, intake_gate.generation()))
        await asyncio.sleep(0.05)
        (config.INCOMING_DIR / D).unlink()
        intake_gate.reopen()
        assert await receiving is None

    asyncio.run(scenario())
    assert not pickup_access.has_photo(D)


def test_event_from_before_a_restore_does_not_touch_the_restored_photo(host, gate, monkeypatch):
    """還原前相機送來 IMG_0007.jpg，處理到一半就還原；備份裡剛好也有同一個檔名，它的取件碼不能被當成舊的停用。"""
    async def scenario(waiting_for_the_file):
        async def ready(_name):
            if waiting_for_the_file:
                await replace()
            return True

        async def replace():
            assert await intake_gate.close(1)
            host.photo("IMG_0007.jpg", b"from the backup")
            pickup_codes.issue_code("IMG_0007.jpg")
            intake_gate.reopen()

        monkeypatch.setattr(photo_library, "wait_until_readable", ready)
        if waiting_for_the_file:
            await lifecycle._handle_watched_photo("IMG_0007.jpg")
        else:
            seen = intake_gate.generation()
            await replace()
            assert await photo_library.receive("IMG_0007.jpg", seen) is None

    for waiting in (True, False):
        asyncio.run(scenario(waiting))
        assert host.usable(pickup_codes.code_by_file["IMG_0007.jpg"])
        pickup_codes.forget_codes(["IMG_0007.jpg"])


def test_incomplete_file_check_is_repeated_after_a_restore(host, gate, monkeypatch):
    """還原前傳到一半的檔案，還原後同一個檔名已經是完整的照片：不可改名成 .incomplete。"""
    monkeypatch.setattr(config, "INCOMING_READ_ATTEMPTS", 1)
    good = io.BytesIO()
    Image.new("RGB", (32, 24), "teal").save(good, "JPEG")
    host.photo("IMG_0008.jpg", good.getvalue()[:200])
    real = photo_library.photo_metadata.validate_photo

    def validate(content):
        if len(content) == 200:
            intake_gate._closed = True
        real(content)

    monkeypatch.setattr(photo_library.photo_metadata, "validate_photo", validate)

    async def scenario():
        checking = asyncio.create_task(photo_library.wait_until_readable("IMG_0008.jpg"))
        while not intake_gate.closed():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        host.photo("IMG_0008.jpg", good.getvalue())
        intake_gate.reopen()
        assert await asyncio.wait_for(checking, 10)

    asyncio.run(scenario())
    assert (config.INCOMING_DIR / "IMG_0008.jpg").read_bytes() == good.getvalue()


def test_reset_waits_for_a_selfie_that_is_still_being_saved(host, gate, monkeypatch):
    """寫入照片與建立取件碼是同一件工作：重置不能插在中間，留下沒有清掉的照片。"""
    monkeypatch.setattr(reset, "_RESET_STEPS", (("incoming_photos", reset._reset_photos_in_thread),))
    saving, go = threading.Event(), threading.Event()

    def save():
        saving.set()
        assert go.wait(10)
        return host.photo(D)

    async def scenario():
        loop = asyncio.get_running_loop()
        selfie = asyncio.create_task(photo_library.save_and_publish(save, "selfie"))
        await loop.run_in_executor(None, saving.wait, 10)
        app_state.reset_active = True
        running = asyncio.create_task(reset._exclusive_reset("admin", []))
        await asyncio.sleep(0.1)
        assert (config.INCOMING_DIR / A).exists()  # 還沒開始刪除
        go.set()
        _, code = await selfie
        assert (await running)["ok"]
        return code

    code = asyncio.run(scenario())
    assert not list(config.INCOMING_DIR.iterdir()) and pickup_access.code_used(code) and pickup_access.locate(code) is None
    assert not app_state.reset_active and not intake_gate.closed()


def test_cancelled_reset_stays_exclusive_until_the_deletion_is_done(host, gate, monkeypatch):
    monkeypatch.setattr(reset, "_RESET_STEPS", (("incoming_photos", reset._reset_photos_in_thread),))
    slow = Slow(monkeypatch, reset, "_delete_all_photos")
    monkeypatch.setattr(reset.web, "require_super_admin", lambda *_args: "admin")
    monkeypatch.setattr(reset.storage_jobs, "require_free", lambda: None)
    monkeypatch.setattr(reset.storage_jobs, "require_idle", lambda _request: None)

    class Confirmed:
        async def confirm(self, *_args):
            return None

    @contextlib.asynccontextmanager
    async def allowed(_permit):
        yield

    monkeypatch.setattr(reset.web, "sensitive_change", allowed)

    async def scenario():
        request = asyncio.create_task(reset.reset_system(None, None, None, Confirmed()))
        await slow.until_entered()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert app_state.reset_active and intake_gate.closed()
        slow.go.set()
        await reset._running

    asyncio.run(scenario())
    assert not app_state.reset_active and not intake_gate.closed() and not list(config.INCOMING_DIR.iterdir())


def test_requests_already_running_can_finish_before_a_restore_closes_the_gate(host, gate):
    """還原先等進行中的請求結束：這時上傳還沒進到收件，不能反過來等還原。"""
    async def scenario():
        app_state.maintenance_active = True
        return await asyncio.wait_for(photo_library.save_and_publish(lambda: host.photo(D), "upload"), 5)

    assert host.usable(asyncio.run(scenario())[1])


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
        assert await intake_gate.close(10)

    asyncio.run(scenario())
    assert host.usable(host.record(D)["code"])


def test_reset_waits_for_intake_and_leaves_no_photo_or_code(host, gate):
    asyncio.run(reset._reset_photos_in_thread())
    assert not list(config.INCOMING_DIR.iterdir()) and not config.PICKUP_ACCESS_FILE.exists() and pickup_codes.code_by_file == {}
    host.restart()
    assert not any(host.usable(code) for code in host.codes.values())
    assert all(pickup_access.code_used(code) for code in host.codes.values())
    assert host.usable(host.take(D))


def test_selfies_camera_photos_and_uploads_at_the_same_moment_never_share_a_file(host, monkeypatch):
    monkeypatch.setattr(photo_library.time, "time", lambda: 1_700_000_000.0)
    monkeypatch.setattr(selfie.composite_service, "photo_pixels", lambda _data: 1)
    monkeypatch.setattr(selfie.composite_service, "compose", lambda *_args: None)
    monkeypatch.setattr(selfie.composite_service, "encode_jpeg", lambda _image: b"selfie")
    monkeypatch.setattr(selfie.template_service, "open_template", lambda _data: None)
    template = host.root / "template.png"
    template.write_bytes(b"")
    monkeypatch.setattr(selfie.template_store, "template_path", lambda _id: template)

    def one(index):
        if index % 3 == 0:
            return selfie._composite_job("t", [], [], []), b"selfie"
        content = b"%d" % index
        if index % 3 == 1:
            return photo_library.save_new_photo("selfie.jpg", content), content
        folder = config.INCOMING_DIR / f"camera{index}"
        folder.mkdir()
        (folder / "selfie.jpg").write_bytes(content)
        return photo_library._rename_to_unique(f"camera{index}/selfie.jpg"), content

    with ThreadPoolExecutor(8) as pool:
        made = list(pool.map(one, range(45)))
    assert len({name for name, _ in made}) == 45
    assert all((config.INCOMING_DIR / name).read_bytes() == content for name, content in made)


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


def test_the_event_loop_never_waits_for_the_disk_or_the_lock(host, gate, monkeypatch):
    """讀寫授權檔、受保護紀錄與排隊等寫入的，都不是事件迴圈的執行緒；收件期間其他請求照常處理。"""
    monkeypatch.setattr(photo_deletion, "_active", 1)
    used, loops = [], []

    class Watched:
        def __init__(self, lock):
            self.lock = lock

        def __enter__(self):
            used.append(("lock", threading.get_ident()))
            return self.lock.__enter__()

        def __exit__(self, *args):
            return self.lock.__exit__(*args)

    monkeypatch.setattr(pickup_access, "_lock", Watched(pickup_access._lock))
    for owner, name in ((pickup_access, "_write_access"), (pickup_records, "write_guard"),
                        (pickup_records, "write_ledger"), (pickup_access, "_hash_file"),
                        (pickup_codes, "save_photo_codes")):
        real = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda *args, _real=real, _name=name, **kwargs: (
            used.append((_name, threading.get_ident())), _real(*args, **kwargs))[1])
    host.photo(D)

    async def scenario():
        loops.append(threading.get_ident())
        await photo_library.publish(D)
        await photo_library.receive(host.photo("IMG_0001.jpg"), intake_gate.generation())
        await photo_library.save_and_publish(lambda: host.photo(name_of(9)), "upload")
        await photo_deletion.carry_out(photo_deletion.Deletion([A], None))
        await asyncio.get_running_loop().run_in_executor(None, restore_flow._reload_photos_after_restore)
        restore_flow._reload_state_after_restore()
        await reset._reset_photos_in_thread()

    asyncio.run(scenario())
    assert {name for name, _ in used} == {"lock", "_write_access", "write_guard", "write_ledger", "_hash_file", "save_photo_codes"}
    assert not [name for name, thread in used if thread == loops[0]]
