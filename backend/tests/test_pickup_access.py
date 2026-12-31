"""取件授權的資料：遷移、遺失與損壞、每一個寫入點中斷、照片被換掉、歷史取件碼與退版。

「中斷」是程序在寫入之前或之後立刻結束，接著只靠磁碟上的檔案重新啟動。
"""
import json
import logging
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import (
    config, persistence, photo_library, pickup_access, pickup_codes, pickup_data, pickup_recovery, pickup_records, private_dir,
    thumbnails,
)
from app.routes import reset
from pickup_helpers import Crash, Snapshot, name_of, open_shown, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用

ACCESS, CODES = "pickup_access.json", "photo_codes.json"
GUARD, LEDGER = "pickup-guard.json", "pickup-ledger.json"
OLD_CODES = {name_of(0): "ABC234", name_of(1): "DEF567", "IMG_0001.jpg": "GHJ89KLM"}
UNLIMITED = {"session_id": "unlimited", "until": None}


def _held(shop, *names):  # noqa: F811
    return {shop.record(name)["reason"] for name in names} if all(shop.record(name)["state"] == "held" for name in names) else None


def _nothing_usable(shop, codes):  # noqa: F811
    assert not any(shop.usable(code) for code in codes)
    assert not set(codes) & set(shop.codes_file().values())


def _crash_points(shop, writes, operation):  # noqa: F811
    """先完整執行一次，得到所有寫入點；呼叫端再從同樣的狀態逐一中斷。"""
    writes.start()
    operation()
    return [(index, when) for index in range(1, len(writes.log) + 1) for when in ("before", "after")], list(writes.log)


def _interrupted_everywhere(shop, writes, operation, check):  # noqa: F811
    """在每個寫入點中斷、重新啟動並檢查；再重新啟動兩次，結果必須完全相同。回傳寫入順序。"""
    before = Snapshot(shop)
    points, order = _crash_points(shop, writes, operation)
    assert points
    for point in points:
        before.restore()
        writes.start()
        shop.restart()
        writes.start(point)
        with pytest.raises(Crash):
            operation()
        writes.start()
        shop.restart()
        state = json.dumps(shop.state(), sort_keys=True)
        check(point, order)
        for _ in range(2):
            shop.restart()
            assert json.dumps(shop.state(), sort_keys=True) == state, (point, order)
    before.restore()
    writes.start()
    shop.restart()
    return order


# ── 首次遷移 ───────────────────────────────────────────────

def test_upgrade_keeps_every_code_and_gives_each_photo_its_own_identity(shop):  # noqa: F811
    codes = {name_of(index): code for index, code in enumerate(
        ("".join(pair) + "2345" for pair in zip("ABCDEFGHJK" * 30, sorted("ABCDEFGHJKLMNPQRSTUVWXYZ234567" * 10))))}
    codes = dict(zip(codes, dict.fromkeys(codes.values())))
    shop.upgrade_from(codes)
    before = shop.codes_file()
    shop.restart()
    assert shop.codes_file() == before and not pickup_codes.code_by_file  # 確認之前只是暫停，取件碼都在
    assert shop.confirm_upgrade() == len(codes)
    assert shop.codes_file() == before == codes == pickup_codes.code_by_file
    assert all(pickup_access.locate(code) == config.INCOMING_DIR / name for name, code in codes.items())
    access = shop.access()
    assert len(access["photos"]) == len(access["grants"]) == len(codes)
    for name in codes:
        record = shop.record(name)
        assert (record["session_id"], record["state"], record["until"], record["version"], record["replaces"]) == (
            "unlimited", "active", None, 2, None)
        assert record["issued_at"] is None  # 舊資料沒有記錄，不編造
    assert json.loads((shop.private / GUARD).read_text())["state"] == "complete"
    shop.restart()
    assert shop.codes_file() == before and pickup_access.history_complete()


def test_restart_keeps_identities_codes_and_terms(shop):  # noqa: F811
    shop.upgraded_from(OLD_CODES)
    code = shop.take(name_of(5))
    first = shop.state()
    shop.restart()
    assert shop.state() == first and shop.usable(code)
    assert shop.record(name_of(5))["photo"]["sha256"] and shop.record(name_of(5))["issued_at"]


def test_first_migration_interrupted_at_every_write(shop, writes):  # noqa: F811
    shop.upgrade_from(OLD_CODES)

    def check(point, order):
        assert set(shop.codes_file().values()) == set(OLD_CODES.values()), (point, order)
        assert not any(shop.usable(code) for code in OLD_CODES.values()), (point, order)  # 重做也不會跳過確認
        assert {grant["reason"] for grant in pickup_access._data.grants.values()} == {"upgrade"}, (point, order)
        assert pickup_access.status()["upgrade"]["count"] == len(OLD_CODES) and not pickup_access.intake_open()

    before = Snapshot(shop)
    points, order = _crash_points(shop, writes, shop.restart)
    assert order == [GUARD, LEDGER, ACCESS, GUARD, CODES]  # 遷移中 → 歷史碼 → 授權檔 → 完成 → 註明取件碼檔案由新版產生
    for point in points:
        before.restore()
        shutil.rmtree(shop.private, ignore_errors=True)
        writes.start(point)
        with pytest.raises(Crash):
            shop.restart()
        writes.start()
        shop.restart()
        check(point, order)
        state = shop.state()
        shop.restart()
        assert shop.state() == state
        shop.confirm_upgrade()
        shop.restart()
        assert all(shop.usable(code) for code in OLD_CODES.values()) and pickup_access.history_complete(), (point, order)


@pytest.mark.parametrize("content", ["{broken", '["list"]', '{"a.jpg": "SAME22", "b.jpg": "SAME22"}'])
def test_first_migration_never_treats_damaged_codes_as_no_codes(shop, content):  # noqa: F811
    shop.photo(name_of(0))
    config.PHOTO_CODES_FILE.write_text(content, encoding="utf-8")
    with pytest.raises(RuntimeError):
        shop.restart()
    assert config.PHOTO_CODES_FILE.read_text(encoding="utf-8") == content and not config.PICKUP_ACCESS_FILE.exists()


def test_new_host_without_photos_takes_the_first_photo(shop):  # noqa: F811
    shop.restart()
    assert not config.PICKUP_ACCESS_FILE.exists()
    shop.restart()
    code = shop.take(name_of(0))
    shop.restart()
    assert shop.usable(code)


# ── 遷移完成後，任何檔案遺失、損壞或不一致 ─────────────────────

def _lose(shop, name):  # noqa: F811
    (config.PICKUP_ACCESS_FILE if name == ACCESS else shop.private / name).unlink()


def _damage(shop, name):  # noqa: F811
    (config.PICKUP_ACCESS_FILE if name == ACCESS else shop.private / name).write_bytes(b'{"format": 1, "photos": ')


@pytest.fixture
def used(shop):  # noqa: F811
    """已經遷移完成、有三張舊照片與一張新照片的主機。"""
    shop.upgraded_from({name: code for name, code in OLD_CODES.items() if name != "IMG_0001.jpg"} | {name_of(2): "GHJ89KLM"})
    shop.codes = [*OLD_CODES.values(), shop.take(name_of(3))]
    shop.names = [name_of(index) for index in range(4)]
    return shop


@pytest.mark.parametrize("break_it", [_lose, _damage])
def test_losing_the_access_file_pauses_everything_but_keeps_the_codes(used, break_it):
    break_it(used, ACCESS)
    for _ in range(2):
        used.restart()
        _nothing_usable(used, used.codes)
        assert _held(used, *used.names) == {"data-lost"}
        assert [used.record(name)["code"] for name in used.names] == used.codes  # 開放之後仍是原本的碼
    new = used.take(name_of(9))  # 收件政策另外記在受保護資料夾，仍然確定
    assert used.usable(new)
    if break_it is _damage:
        assert list(config.STORAGE_DIR.glob("damaged/*pickup_access*"))


@pytest.mark.parametrize("break_it", [_lose, _damage])
def test_losing_the_guard_pauses_existing_and_new_photos(used, break_it):
    break_it(used, GUARD)
    used.restart()
    _nothing_usable(used, used.codes)
    assert _held(used, *used.names) == {"guard-lost"}
    new = used.take(name_of(9))
    assert (config.INCOMING_DIR / name_of(9)).is_file() and not used.usable(new)
    assert _held(used, name_of(9)) == {"intake-unknown"} and not pickup_access.intake_open()
    used.restart()
    _nothing_usable(used, [*used.codes, new])


@pytest.mark.parametrize("break_it", [_lose, _damage])
def test_losing_the_history_keeps_access_but_says_so(used, break_it):
    pickup_codes.forget_codes([name_of(0)])
    break_it(used, LEDGER)
    used.restart()
    assert not used.usable(used.codes[0]) and all(used.usable(code) for code in used.codes[1:])
    assert not pickup_access.history_complete() and pickup_access.status()["history_complete"] is False
    assert len(used.take(name_of(9))) == 8  # 以前幾乎都是 6 碼，改發 8 碼不會重複
    used.restart()
    assert not pickup_access.history_complete()


def test_history_that_got_shorter_is_not_trusted_as_complete(used):
    old = (used.private / LEDGER).read_bytes()
    pickup_codes.forget_codes([name_of(0)])
    (used.private / LEDGER).write_bytes(old)
    used.restart()
    assert not pickup_access.history_complete()


def test_losing_the_whole_protected_folder_is_not_a_first_upgrade(used):
    config.ACCOUNTS_FILE.write_text(json.dumps([{"username": "admin", "user_id": "u1", "auth_version": 1, "password_hash": "-", "salt": "-"}]))
    config.PICKUP_ACCESS_FILE.unlink()
    shutil.rmtree(used.private)
    config.PHOTO_CODES_FILE.write_text(json.dumps(dict(zip(used.names, used.codes))))
    used.restart()
    _nothing_usable(used, used.codes)
    assert not pickup_access.intake_open() and not pickup_access.history_complete()


@pytest.mark.parametrize("files", [(ACCESS, GUARD), (ACCESS, LEDGER), (GUARD, LEDGER), (ACCESS, CODES)])
def test_losing_two_files_never_opens_anything(used, files):
    for name in files:
        config.PHOTO_CODES_FILE.unlink() if name == CODES else _lose(used, name)
    used.restart()
    _nothing_usable(used, used.codes)


def test_codes_file_alone_decides_nothing(used):
    """photo_codes.json 是副本：損壞、遺失或被改寫都不影響取件，也不能用它開放取件。"""
    for content in ("{broken", "{}", json.dumps({name_of(0): "HACK22", name_of(1): "HACK33"})):
        config.PHOTO_CODES_FILE.write_text(content)
        used.restart()
        assert all(used.usable(code) for code in used.codes)
        assert not used.usable("HACK22") and not used.usable("HACK33")
        assert sorted(used.codes_file().values()) == sorted(used.codes)


def test_older_copy_of_the_access_file_does_not_bring_back_a_code(used):
    old = config.PICKUP_ACCESS_FILE.read_bytes()
    pickup_codes.forget_codes([name_of(1)], pickup_access.REPLACED)
    config.PICKUP_ACCESS_FILE.write_bytes(old)
    used.restart()
    _nothing_usable(used, used.codes)
    assert _held(used, name_of(0), name_of(2)) == {"stale"} and used.record(name_of(1))["state"] == "revoked"


def test_access_file_of_another_host_is_not_accepted(used):
    other = used.access() | {"store_id": "0" * 16, "restrictions": 99}
    config.PICKUP_ACCESS_FILE.write_text(json.dumps(other))
    used.restart()
    _nothing_usable(used, used.codes)
    assert not pickup_access.intake_open()


def test_older_guard_does_not_loosen_a_newer_access_file(used):
    old = (used.private / GUARD).read_bytes()
    pickup_codes.forget_codes([name_of(1)], pickup_access.REPLACED)
    (used.private / GUARD).write_bytes(old)
    used.restart()
    assert not used.usable(used.codes[1]) and used.usable(used.codes[0])


def test_newer_format_is_left_untouched_and_everything_is_paused(used):
    newer = json.dumps(used.access() | {"format": config.PICKUP_FORMAT_VERSION + 1})
    config.PICKUP_ACCESS_FILE.write_text(newer)
    used.restart()
    for code in used.codes:
        with pytest.raises(pickup_access.UnavailableError):
            pickup_access.locate(code)
    used.photo(name_of(9))
    assert pickup_codes.issue_code(name_of(9)) == (None, False)  # 照片留著，修好後重新啟動再補
    assert config.PICKUP_ACCESS_FILE.read_text() == newer and (config.INCOMING_DIR / name_of(9)).is_file()
    assert pickup_access.status()["problem"]


@pytest.mark.parametrize("name", [GUARD, LEDGER])
def test_newer_protected_record_is_left_untouched(used, name):
    good = (used.private / name).read_bytes()
    newer = json.dumps(json.loads(good) | {"format": config.PICKUP_FORMAT_VERSION + 1}).encode()
    private_dir.replace_file(name, newer, "x")
    used.restart()
    assert pickup_access.problem() and (used.private / name).read_bytes() == newer
    with pytest.raises(pickup_access.UnavailableError):
        pickup_access.locate(used.codes[0])
    private_dir.replace_file(name, good, "x")
    used.restart()
    assert all(used.usable(code) for code in used.codes)


@pytest.mark.parametrize("lost", ["guard", "openings", "restrictions"])
def test_photo_missing_from_an_uncertain_copy_waits_for_the_admin(used, lost):
    """授權檔是較早的副本（或無從比對）時，資料夾裡它沒有的照片可能被暫停或停用過：不可當成新照片開放。"""
    older = config.PICKUP_ACCESS_FILE.read_bytes()
    name = name_of(8)
    code = used.take(name)
    if lost == "restrictions":
        data = pickup_access._data.copy()
        data.change_grant(data.current(name)[1], state="held", reason="restored")
        pickup_access._save_tighter(data, [], [name])
    elif lost == "openings":
        data = pickup_access._data.copy()
        pickup_access._save_looser(data, [], [])
    else:
        _lose(used, GUARD)
    config.PICKUP_ACCESS_FILE.write_bytes(older)
    config.PHOTO_CODES_FILE.unlink()
    used.restart()
    assert used.record(name)["state"] == "held" and not used.usable(code)
    assert not any(used.usable(known) for known in used.codes)
    used.restart()
    assert used.record(name)["state"] == "held"


def test_first_migration_that_cannot_be_saved_keeps_the_only_copy_of_the_codes(shop, writes):  # noqa: F811
    """授權檔寫不進去時，photo_codes.json 是唯一的取件碼資料：還沒保存之前不可改寫。"""
    shop.upgrade_from({name: code for name, code in OLD_CODES.items() if name != "IMG_0001.jpg"} | {"gone.jpg": "GHJ89KLM"})
    (config.INCOMING_DIR / "gone.jpg").unlink()
    before = config.PHOTO_CODES_FILE.read_bytes()
    writes.broken = {ACCESS}
    shop.restart()
    assert config.PHOTO_CODES_FILE.read_bytes() == before and shop.record(name_of(0))["code"] == "ABC234"
    assert not pickup_access.retry_save() and config.PHOTO_CODES_FILE.read_bytes() == before
    writes.broken = set()
    assert pickup_access.retry_save()
    shop.restart()
    shop.confirm_upgrade()
    assert shop.usable("ABC234") and shop.usable("DEF567")


def test_unreadable_file_is_not_treated_as_lost(used, monkeypatch):
    before = config.PICKUP_ACCESS_FILE.read_bytes()
    real = persistence.read_json

    def refuse(path, valid, *intact):
        if path == config.PICKUP_ACCESS_FILE:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, valid, *intact)

    monkeypatch.setattr(persistence, "read_json", refuse)
    used.restart()
    with pytest.raises(pickup_access.UnavailableError):
        pickup_access.locate(used.codes[0])
    assert config.PICKUP_ACCESS_FILE.read_bytes() == before
    monkeypatch.setattr(persistence, "read_json", real)
    used.restart()
    assert all(used.usable(code) for code in used.codes)


# ── 收件政策 ───────────────────────────────────────────────

@pytest.mark.parametrize("files", [(ACCESS,), (GUARD,), (ACCESS, GUARD), (LEDGER,)])
def test_limited_session_never_becomes_unlimited_by_losing_files(used, files):
    used.set_session("s1", 4_000_000_000)
    limited = used.take(name_of(8))
    assert used.usable(limited) and used.record(name_of(8))["session_id"] == "s1"
    for name in files:
        _lose(used, name)
    used.restart()
    new = used.take(name_of(9))
    record = used.record(name_of(9))
    assert record["session_id"] in (None, "s1")
    assert pickup_access._data.intake is None or pickup_access._data.intake["session_id"] == "s1"
    if files != (LEDGER,):
        assert not used.usable(new) and not used.usable(limited)


def test_photo_arriving_after_the_deadline_is_kept_but_paused(used):
    used.set_session("s1", 1_700_000_100)
    code = used.take(name_of(9))
    assert (config.INCOMING_DIR / name_of(9)).is_file() and not used.usable(code) and _held(used, name_of(9)) == {"late"}


def test_expired_and_revoked_grants_stay_closed(used):
    data = pickup_access._data.copy()
    for name, state in ((name_of(0), "expired"), (name_of(1), "revoked")):
        data.change_grant(data.current(name)[1], state=state)
    data.change_grant(data.current(name_of(2))[1], until=1)  # 單筆期限已過
    pickup_access._save_tighter(data, [], [])
    used.restart()
    assert [used.usable(code) for code in used.codes] == [False, False, False, True]


# ── 每一個寫入點中斷 ─────────────────────────────────────────

def test_new_photo_interrupted_at_every_write(used, writes):  # noqa: F811
    def receive():
        used.photo(name_of(9))
        pickup_codes.issue_code(name_of(9))

    def check(point, order):
        code = pickup_codes.code_by_file[name_of(9)]  # 重新啟動後一定補上
        assert used.usable(code) and all(used.usable(code) for code in used.codes)

    assert _interrupted_everywhere(used, writes, receive, check) == [ACCESS, CODES]


def test_deleted_photo_interrupted_at_every_write(used, writes):  # noqa: F811
    path, content = config.INCOMING_DIR / name_of(0), (config.INCOMING_DIR / name_of(0)).read_bytes()

    def delete():
        path.write_bytes(content)
        path.unlink()
        pickup_codes.forget_codes([name_of(0)])

    def check(point, order):
        pickup_codes.forget_codes(photo_library.missing_photos())
        assert not used.usable(used.codes[0]) and pickup_access.code_used(used.codes[0]), (point, order)
        assert all(used.usable(code) for code in used.codes[1:])

    before = Snapshot(used)
    points, order = _crash_points(used, writes, delete)
    assert order == [LEDGER, ACCESS, GUARD, CODES]  # 越會收緊的越先寫
    for point in points:
        before.restore()
        writes.start()
        used.restart()
        writes.start(point)
        with pytest.raises(Crash):
            delete()
        writes.start()
        used.restart()
        check(point, order)


def test_revoked_code_interrupted_at_every_write_stays_closed_once_recorded(used, writes):  # noqa: F811
    """檔案還在、授權被結束（例如確認成另一張照片）：寫入歷史之後，任何一步中斷都不會再開放。"""
    def check(point, order):
        recorded = point != (1, "before")
        assert used.usable(used.codes[0]) is not recorded, (point, order)
        assert all(used.usable(code) for code in used.codes[1:]) or recorded

    order = _interrupted_everywhere(
        used, writes, lambda: pickup_codes.forget_codes([name_of(0)], pickup_access.REPLACED), check)
    assert order == [LEDGER, ACCESS, GUARD, CODES]


@pytest.fixture
def paused(used):
    """授權檔遺失過，四張照片都暫停中。"""
    _lose(used, ACCESS)
    used.restart()
    assert pickup_access.status()["openable"] == 4
    return used


def test_reopening_interrupted_at_every_write_only_counts_when_complete(paused, writes):  # noqa: F811
    def check(point, order):
        done = point[0] > order.index(GUARD) + 1 or point == (order.index(GUARD) + 1, "after")
        assert [paused.usable(code) for code in paused.codes] == [done] * 4, (point, order)

    order = _interrupted_everywhere(paused, writes, lambda: open_shown(), check)
    assert order == [ACCESS, GUARD, CODES]


@pytest.mark.parametrize("broken", [ACCESS, GUARD])
def test_reopening_that_cannot_be_saved_opens_nothing_now_or_later(paused, writes, broken):  # noqa: F811
    writes.broken = {broken}
    with pytest.raises(OSError):
        open_shown()
    writes.broken = set()
    _nothing_usable(paused, paused.codes)
    paused.restart()
    _nothing_usable(paused, paused.codes)
    assert open_shown() == 4  # 之後仍可以正常開放
    paused.restart()
    assert all(paused.usable(code) for code in paused.codes)


def test_reopening_fails_and_the_old_data_cannot_be_written_back(paused, monkeypatch):
    """授權檔已經是「開放」，確認紀錄與寫回都失敗：重新啟動後仍然是暫停。"""
    real = persistence.atomic_write_text
    calls = []

    def once(path, content):
        if path == config.PICKUP_ACCESS_FILE:
            calls.append(path)
            if len(calls) > 1:
                raise OSError(28, "No space left on device")
        real(path, content)

    def refuse(*_args):
        raise private_dir.PrivateDirError("寫不進去")

    with monkeypatch.context() as patch:
        patch.setattr(persistence, "atomic_write_text", once)
        patch.setattr(private_dir, "replace_file", refuse)
        with pytest.raises(OSError):
            open_shown()
    assert len(calls) == 2 and {grant["state"] for grant in paused.access()["grants"].values()} == {"active"}
    assert not any(paused.usable(code) for code in paused.codes)
    paused.restart()
    _nothing_usable(paused, paused.codes)
    assert _held(paused, *paused.names) == {"unconfirmed"}


def test_setting_the_intake_policy_interrupted_at_every_write(used, writes):  # noqa: F811
    _lose(used, GUARD)
    used.restart()

    def check(point, order):
        done = point[0] == 3 or point == (2, "after")
        assert pickup_access.intake_open() is done, (point, order)
        assert not any(used.usable(code) for code in used.codes)  # 已經暫停的不會跟著開放

    order = _interrupted_everywhere(used, writes, lambda: pickup_access.set_unlimited_intake(pickup_access.intake_version()), check)
    assert order == [ACCESS, GUARD, CODES]


def test_clearing_everything_interrupted_at_every_write(used, writes):  # noqa: F811
    def clear():
        for path in list(config.INCOMING_DIR.iterdir()):
            path.unlink()
        pickup_access.clear()

    before = Snapshot(used)
    points, order = _crash_points(used, writes, clear)
    assert order == [LEDGER, GUARD, f"刪除 {ACCESS}", CODES]
    for point in points:
        before.restore()
        writes.start()
        used.restart()
        writes.start(point)
        with pytest.raises(Crash):
            clear()
        writes.start()
        used.restart()
        pickup_codes.forget_codes(photo_library.missing_photos())
        assert not any(used.usable(code) for code in used.codes)
        assert all(pickup_access.code_used(code) for code in used.codes), (point, order)
        assert used.usable(used.take(name_of(20))), point  # 下一場活動照常取件


# ── 停用寫不進磁碟 ───────────────────────────────────────────

@pytest.mark.parametrize("broken", [{ACCESS}, {GUARD}, {ACCESS, GUARD, LEDGER}])
def test_disabling_works_at_once_even_when_the_disk_refuses(used, writes, broken):  # noqa: F811
    writes.broken = broken
    with pytest.raises(pickup_access.NotSavedError):
        pickup_codes.forget_codes([name_of(0)], pickup_access.REPLACED)
    assert not used.usable(used.codes[0]) and pickup_access.status()["unsaved"] and not pickup_access.retry_save()
    writes.broken = set()
    assert pickup_access.retry_save() and not pickup_access.status()["unsaved"]
    used.restart()
    assert not used.usable(used.codes[0]) and all(used.usable(code) for code in used.codes[1:])


# ── 歷史取件碼 ─────────────────────────────────────────────

def test_used_codes_are_never_given_to_another_photo(used, monkeypatch):
    gone = used.codes[0]
    (config.INCOMING_DIR / name_of(0)).unlink()
    pickup_codes.forget_codes([name_of(0)])
    used.restart()
    offers = iter([gone, used.codes[1], gone, "NEW234"])
    monkeypatch.setattr(pickup_codes, "_generate_code", lambda length=6: next(offers))
    assert used.take(name_of(9)) == "NEW234"


def test_full_history_keeps_every_old_record_and_still_disables(used, monkeypatch):
    pickup_codes.forget_codes([name_of(0)], pickup_access.REPLACED)
    kept = json.loads((used.private / LEDGER).read_text())["entries"]
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", (used.private / LEDGER).stat().st_size + 10)
    pickup_codes.forget_codes([name_of(1)], pickup_access.REPLACED)
    assert json.loads((used.private / LEDGER).read_text())["entries"] == kept
    for _ in range(2):
        assert not used.usable(used.codes[1]) and not pickup_access.history_complete()
        assert pickup_access.status()["history_warning"]
        used.restart()
    assert len(used.take(name_of(9))) == 8


def test_full_history_does_not_block_a_real_reset(used, monkeypatch):
    """正式的重置先停用取件碼、再清除授權：前一步寫不進去的紀錄，不能讓後一步也失敗。"""
    kept = json.loads((used.private / LEDGER).read_text())["entries"]
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", (used.private / LEDGER).stat().st_size + 10)
    deleted, failures, _ = reset._delete_all_photos()
    assert len(deleted) == len(used.codes) and not failures and not config.PICKUP_ACCESS_FILE.exists()
    assert all(pickup_access.code_used(code) for code in used.codes)  # 這次執行期間仍然記得
    assert json.loads((used.private / LEDGER).read_text())["entries"] == kept
    used.restart()
    assert not pickup_access.history_complete() and len(used.take(name_of(9))) == 8


def test_records_that_could_not_be_written_are_kept_for_the_next_write(used, writes):  # noqa: F811
    writes.broken = {LEDGER}
    pickup_codes.forget_codes([name_of(0)], pickup_access.REPLACED)
    writes.broken = set()
    pickup_codes.forget_codes([name_of(1)], pickup_access.REPLACED)
    saved = pickup_records.read_ledger()
    assert all(saved.find(code)[0] == pickup_records.ENDED for code in used.codes[:2])


def test_unreadable_records_leave_existing_photos_alone(used, monkeypatch):
    """讀不到紀錄時分不出哪些照片已經有授權：不改名、不發碼，修好之後取件碼與暫停狀態都還在。"""
    used.photo("IMG_0001.jpg")
    config.PICKUP_ACCESS_FILE.unlink()
    for path in used.private.glob("pickup-*"):
        path.unlink()
    config.PHOTO_CODES_FILE.write_text(json.dumps({"IMG_0001.jpg": "CAMRA2"}))
    used.restart()
    used.confirm_upgrade()
    assert used.usable("CAMRA2")
    good = config.PICKUP_ACCESS_FILE.read_text(encoding="utf-8")
    config.PICKUP_ACCESS_FILE.write_text(json.dumps(json.loads(good) | {"format": 99}), encoding="utf-8")
    before = {path.name for path in config.INCOMING_DIR.iterdir()}
    used.restart()
    assert pickup_access.problem() and {path.name for path in config.INCOMING_DIR.iterdir()} == before
    config.PICKUP_ACCESS_FILE.write_text(good, encoding="utf-8")
    used.restart()
    assert used.usable("CAMRA2")


def test_full_history_does_not_block_a_reset(used, monkeypatch):
    pickup_codes.forget_codes([name_of(0)], pickup_access.REPLACED)
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", (used.private / LEDGER).stat().st_size + 10)
    pickup_access.clear()
    assert pickup_access.code_used(used.codes[0]) and not pickup_access.history_complete()
    used.restart()
    assert pickup_access.code_used(used.codes[0]) and not pickup_access.history_complete()


@pytest.mark.parametrize("spare", [0, 1])
def test_full_history_can_still_say_it_is_incomplete(used, monkeypatch, spare):
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", (used.private / LEDGER).stat().st_size + spare)
    pickup_access.clear()
    used.restart()
    assert not pickup_access.history_complete() and len(pickup_codes._unused_code(pickup_access._data)) == 8


@pytest.mark.parametrize("break_it", [_lose, _damage])
def test_incomplete_history_is_remembered_even_without_the_access_file(used, monkeypatch, break_it):
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", (used.private / LEDGER).stat().st_size)
    pickup_codes.forget_codes([name_of(0)])
    break_it(used, ACCESS)
    used.restart()
    assert not pickup_access.history_complete() and len(pickup_codes._unused_code(pickup_access._data)) == 8


def test_records_contain_no_readable_code(used):
    pickup_codes.forget_codes([name_of(0)])
    for name in (GUARD, LEDGER):
        text = (used.private / name).read_text()
        assert not any(code in text for code in used.codes)


# ── 照片被換掉 ─────────────────────────────────────────────

def test_photo_overwritten_by_another_program_is_paused_at_once(used):
    name, code = name_of(3), used.codes[3]
    before = used.record(name)
    used.overwrite(name, b"someone else")
    assert pickup_access.locate(code) is None  # 還沒檢查之前就已經領不到
    used.check()
    record = used.record(name)
    assert (record["photo_id"], record["grant_id"], record["code"], record["state"]) == (
        before["photo_id"], before["grant_id"], code, "active")  # 原授權保留
    assert record["photo"]["changed"]["sha256"] != before["photo"]["sha256"] == record["photo"]["sha256"]
    assert code not in used.codes_file().values()
    used.restart()
    assert pickup_access.locate(code) is None and pickup_access.status()["changed"] == 1


def test_overwriting_with_the_original_content_again_still_needs_a_confirmation(used):
    original = (config.INCOMING_DIR / name_of(3)).read_bytes()
    used.overwrite(name_of(3), b"someone else")
    used.check()
    used.overwrite(name_of(3), original)
    used.check()
    assert pickup_access.locate(used.codes[3]) is None


def test_only_the_modification_time_changed(used):
    """內容相同就是同一張：同步或備份軟體改動時間後，檢查過就恢復。"""
    path = config.INCOMING_DIR / name_of(3)
    used.overwrite(name_of(3), path.read_bytes())
    used.check()
    assert used.usable(used.codes[3]) and not pickup_access.status()["changed"]


def test_old_photo_that_changed_before_its_hash_was_computed(used):
    """遷移來的照片還沒有內容雜湊：無法證明是不是同一張，即使內容沒變也要人工確認。"""
    path = config.INCOMING_DIR / name_of(0)
    assert used.record(name_of(0))["photo"]["sha256"] is None
    used.overwrite(name_of(0), path.read_bytes())
    used.check()
    assert pickup_access.locate(used.codes[0]) is None
    (changed,) = pickup_access.status()["changed_files"]
    assert changed["filename"] == name_of(0) and changed["verified"] is False
    assert used.usable(used.codes[1]) and used.record(name_of(1))["photo"]["sha256"]  # 其他照片補上了雜湊


def test_background_hashing_can_stop_and_continue(used):
    assert pickup_access.status()["unhashed"] == 3
    assert pickup_access.check_photos(lambda: True) is True  # 還原或重置要開始：立刻讓開
    assert pickup_access.status()["unhashed"] == 3 and all(used.usable(code) for code in used.codes)
    assert used.check() is False and pickup_access.status()["unhashed"] == 0
    used.restart()
    assert pickup_access.status()["unhashed"] == 0 and all(used.usable(code) for code in used.codes)


def test_file_that_changes_while_it_is_hashed_is_tried_again(used, monkeypatch):
    monkeypatch.setattr(pickup_access, "_hash_file", lambda path: None)
    used.check()
    assert pickup_access.status()["unhashed"] == 3 and not pickup_access.status()["changed"]


def test_confirming_an_edited_photo_keeps_the_code_and_the_deadline(used, writes):  # noqa: F811
    name, code = name_of(3), used.codes[3]
    data = pickup_access._data.copy()
    data.change_grant(data.current(name)[1], until=4_000_000_000)
    pickup_access._save_new(data)
    before = used.record(name)
    used.overwrite(name, b"retouched")
    used.check()
    used.restart()

    def check(point, order):
        assert used.usable(code) is (point[0] == 3 or point == (2, "after")), (point, order)
        if not used.usable(code):  # 仍要逐張確認，不可變成「全部開放」會一起放行的暫停
            assert pickup_access.photo_state(name)["pickup"] == "changed" and name not in pickup_access._openable(pickup_access._data), point

    seen = pickup_access.revision(name)
    # 每次復原後檔案時間要相同，畫面上看到的版本才一致
    order = _interrupted_everywhere(used, writes, lambda: pickup_access.keep_changed_photo(name, pickup_access.revision(name)), check)
    assert order == [ACCESS, GUARD, CODES] and seen
    pickup_access.keep_changed_photo(name, pickup_access.revision(name))
    after = used.record(name)
    assert used.usable(code)
    assert [after[key] for key in ("photo_id", "grant_id", "code", "until")] == [before[key] for key in ("photo_id", "grant_id", "code", "until")]


def test_confirming_a_different_photo_starts_over_with_new_identities(used):
    name, code = name_of(3), used.codes[3]
    before = used.record(name)
    used.overwrite(name, b"another guest")
    used.check()
    pickup_codes.replace_changed(name, pickup_access.revision(name))
    after = used.record(name)
    assert not used.usable(code) and used.usable(after["code"]) and after["code"] != code
    assert after["photo_id"] != before["photo_id"] and after["grant_id"] != before["grant_id"]
    used.restart()
    assert not used.usable(code) and used.usable(after["code"]) and pickup_access.code_used(code)


def test_confirming_a_different_photo_interrupted_at_every_write(used, writes):  # noqa: F811
    name, code = name_of(3), used.codes[3]
    used.overwrite(name, b"another guest")
    used.check()

    def check(point, order):
        assert not used.usable(code), (point, order)

    order = _interrupted_everywhere(used, writes, lambda: pickup_codes.replace_changed(name, pickup_access.revision(name)), check)
    assert order == [LEDGER, ACCESS, GUARD, CODES, ACCESS, CODES]


@pytest.mark.parametrize("state", ["held", "revoked", "expired"])
def test_replacing_or_confirming_a_file_never_loosens_a_closed_grant(used, state):
    name = name_of(3)
    data = pickup_access._data.copy()
    data.change_grant(data.current(name)[1], state=state, reason="restored" if state == "held" else None)
    pickup_access._save_tighter(data, [], [name])
    used.overwrite(name, b"retouched")
    used.check()
    pickup_access.keep_changed_photo(name, pickup_access.revision(name))
    for _ in range(2):
        assert used.record(name)["state"] == state and not used.usable(used.codes[3])
        used.restart()


def test_confirmation_applies_only_to_the_file_the_admin_saw(used):
    name = name_of(3)
    used.overwrite(name, b"first")
    used.check()
    seen = pickup_access.revision(name)
    used.overwrite(name, b"second")
    for change in (lambda: pickup_access.keep_changed_photo(name, seen), lambda: pickup_codes.replace_changed(name, seen),
                   lambda: pickup_access.keep_changed_photo(name_of(1), pickup_access.revision(name_of(1)))):
        with pytest.raises(pickup_access.ChangedError):
            change()
    assert pickup_access.locate(used.codes[3]) is None


def test_replaced_again_while_waiting_for_the_admin(used):
    """第一次發現之後又被換掉：背景再檢查一次之前，畫面上看到的縮圖還是舊的，不能確認。"""
    name = name_of(3)
    thumb = config.THUMB_DIR / f"{name}.thumb.webp"
    used.overwrite(name, b"first")
    used.check()
    thumb.write_bytes(b"thumbnail of the first file")
    used.overwrite(name, b"second")
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.keep_changed_photo(name, pickup_access.revision(name))
    seen = pickup_access.revision(name)
    used.check()
    assert not thumb.exists() and pickup_access.revision(name) != seen
    thumb.write_bytes(b"written late by a thumbnail job")
    pickup_access.keep_changed_photo(name, pickup_access.revision(name))
    assert not thumb.exists() and used.usable(used.codes[3])


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("moment", ["讀取之後", "寫入之後"])
def test_thumbnail_of_a_file_replaced_meanwhile_is_not_kept(used, monkeypatch, public, moment):
    from PIL import Image
    name = name_of(3)
    source, thumb = config.INCOMING_DIR / name, config.THUMB_DIR / "x.webp"
    Image.new("RGB", (64, 48), "teal").save(source)
    target = "_open_for_thumb" if moment == "讀取之後" else "_write_thumb"
    real = getattr(thumbnails, target)

    def replaced_meanwhile(*args):
        result = real(*args)
        used.overwrite(name, b"another guest")
        return result

    monkeypatch.setattr(thumbnails, target, replaced_meanwhile)
    with pytest.raises(RuntimeError):
        (thumbnails.generate_public_thumbnail if public else thumbnails.generate_thumbnail)(source, thumb)
    assert not thumb.exists()


def test_file_replaced_again_while_it_is_confirmed_as_another_photo_is_not_published(used, writes, monkeypatch):  # noqa: F811
    """admin 看過的是第二張；寫入途中又被換成沒有人看過的第三張。"""
    name = name_of(3)
    used.overwrite(name, b"second")
    used.check()
    real = pickup_access.end
    monkeypatch.setattr(pickup_access, "end", lambda *args: (real(*args), used.overwrite(name, b"third")))
    pickup_codes.replace_changed(name, pickup_access.revision(name))
    code = used.record(name)["code"]
    assert pickup_access.locate(code) is None
    used.check()
    assert pickup_access.photo_state(name)["pickup"] == "changed" and pickup_access.locate(code) is None


def test_confirming_new_content_makes_the_old_open_button_invalid(paused):
    name = name_of(0)
    seen = pickup_access.photo_state(name)["pickup_token"]
    paused.overwrite(name, b"retouched")
    paused.check()
    pickup_access.keep_changed_photo(name, pickup_access.revision(name))
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.open_held([name], seen)
    assert open_shown([name]) == 1


def test_uploads_with_the_same_name_at_the_same_moment_never_share_a_file(shop, monkeypatch):  # noqa: F811
    monkeypatch.setattr(photo_library.time, "time", lambda: 1_700_000_000.0)
    with ThreadPoolExecutor(8) as pool:
        names = list(pool.map(lambda i: photo_library.save_new_photo("IMG_1.jpg", b"%d" % i), range(40)))
    assert len(set(names)) == 40 and [(config.INCOMING_DIR / name).read_bytes() for name in names] == [b"%d" % i for i in range(40)]


# ── 重新開放 ───────────────────────────────────────────────

def test_reopening_covers_only_what_the_admin_saw_and_only_paused_photos(paused):
    seen, first = pickup_access.status()["open_token"], pickup_access.photo_state(name_of(0))["pickup_token"]
    data = pickup_access._data.copy()
    data.change_grant(data.current(name_of(0))[1], state="revoked")
    data.change_grant(data.current(name_of(1))[1], state="expired")
    pickup_access._save_tighter(data, [], [])
    for names, token in ((None, seen), ([name_of(0)], first), ([name_of(3)], first), (None, "")):
        with pytest.raises(pickup_access.ChangedError):
            pickup_access.open_held(names, token)
    paused.overwrite(name_of(2), b"changed")
    paused.check()
    assert open_shown() == 1  # 被換掉的照片要先確認
    assert [paused.usable(code) if index != 2 else pickup_access.locate(code) is not None
            for index, code in enumerate(paused.codes)] == [False, False, False, True]


def test_reopened_photos_survive_another_restart_and_can_be_paused_again(paused):
    assert open_shown([name_of(0)]) == 1
    paused.restart()
    assert [paused.usable(code) for code in paused.codes] == [True, False, False, False]
    _lose(paused, ACCESS)
    paused.restart()
    assert not any(paused.usable(code) for code in paused.codes)


# ── 退回舊版再升級 ──────────────────────────────────────────

def test_photos_taken_by_the_old_version_wait_for_the_admin(used):
    """舊版沒有留下照片內容的紀錄，不能證明取件碼給出去之後照片沒有換過。"""
    pickup_codes.forget_codes([name_of(0)])  # 舊版不認得歷史紀錄
    later, camera = f"{4_000_000_000_000:013d}_new.jpg", "IMG_0007.jpg"
    codes = used.codes_file() | {later: "PRVN22", camera: "CAMRA2", name_of(1): "REASS2"}
    for name in (later, camera):
        used.photo(name)
    config.PHOTO_CODES_FILE.write_text(json.dumps(codes))
    used.restart()
    assert _held(used, later, camera) == {"downgrade"} and not used.usable("PRVN22") and not used.usable("CAMRA2")
    assert used.usable(used.codes[1]) and not used.usable("REASS2")  # 舊版替既有照片補發的碼不採用
    assert pickup_access.code_used("REASS2")
    assert used.usable(used.take(name_of(9)))  # 收件政策沒有變，新照片照常取件
    open_shown()
    used.restart()
    assert used.usable("PRVN22") and used.usable("CAMRA2")


def test_older_access_file_with_newer_codes_never_opens_the_missing_photo(used):
    """授權檔退回還沒有某張照片的副本：收到新照片不算收緊，所以次數看不出來。"""
    older = config.PICKUP_ACCESS_FILE.read_bytes()
    code = used.take(name_of(9))
    used.overwrite(name_of(9), b"another guest")
    config.PICKUP_ACCESS_FILE.write_bytes(older)
    used.restart()
    assert used.record(name_of(9))["state"] == "held" and not used.usable(code)
    assert all(used.usable(code) for code in used.codes)


def test_the_same_older_access_file_twice_never_opens_the_missing_photo(used):
    """第一次換回舊的授權檔後照片暫停、副本也沒有它的碼；再換回一次，不可當成剛收到的新照片。"""
    older = config.PICKUP_ACCESS_FILE.read_bytes()
    name = name_of(8)
    code = used.take(name)
    for _ in range(3):
        config.PICKUP_ACCESS_FILE.write_bytes(older)
        used.restart()
        assert used.record(name)["state"] == "held" and not used.usable(code) and name not in used.codes_file()


def test_photo_that_arrived_paused_stays_paused_after_going_back_to_an_older_copy(used):
    used.set_session("s1", 1)
    older = config.PICKUP_ACCESS_FILE.read_bytes()
    late = used.take(name_of(8))
    config.PICKUP_ACCESS_FILE.write_bytes(older)
    used.restart()
    assert used.record(name_of(8))["state"] == "held" and not used.usable(late)
    assert _held(used, *used.names)  # 看得出授權檔是舊的


def test_old_version_cannot_unpause_by_issuing_new_codes(paused):
    """舊版看不到暫停，會替沒有取件碼的照片補發新碼：回到新版後，舊碼與補發的碼都不能用。"""
    config.PHOTO_CODES_FILE.write_text(json.dumps({name: f"OLDV2{letter}" for name, letter in zip(paused.names, "ABCD")}))
    paused.restart()
    assert not any(paused.usable(code) for code in paused.codes)
    assert not any(paused.usable(f"OLDV2{letter}") for letter in "ABCD")
    assert _held(paused, *paused.names) == {"data-lost"}


# ── 日誌與狀態 ─────────────────────────────────────────────

def test_codes_and_identities_never_reach_the_log_or_the_status(shop, caplog, monkeypatch):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    shop.upgraded_from(OLD_CODES)
    codes = {*OLD_CODES.values(), shop.take(name_of(3)), shop.take(name_of(4))}
    shop.overwrite(name_of(3), b"other")
    shop.check()
    pickup_codes.replace_changed(name_of(3), pickup_access.revision(name_of(3)))
    pickup_codes.forget_codes([name_of(4)])
    _lose(shop, ACCESS)
    shop.restart()
    open_shown()
    codes |= {grant["code"] for grant in pickup_access._data.grants.values() if grant["code"]}
    secrets = codes | set(pickup_access._data.photos) | set(pickup_access._data.grants) | set(pickup_access._ledger.entries)
    seen = caplog.text + json.dumps(pickup_access.status())
    assert caplog.records and not {secret for secret in secrets if secret in seen}


def test_wrong_and_paused_codes_look_the_same_to_locate(paused):
    assert pickup_access.locate(paused.codes[0]) is None and pickup_access.locate("NQSUCH") is None
    assert pickup_access.locate("") is None


def test_every_hold_reason_has_a_text_in_both_languages():
    reasons = {value for name, value in vars(pickup_data).items() if name.isupper() and isinstance(value, str)
               and name not in ("ACTIVE", "HELD", "REVOKED", "EXPIRED", "UNLIMITED", "PENDING", "CONFIRMED", "CLOCK")}
    text = (Path(pickup_data.__file__).parent / "templates/admin/js/i18n.js").read_text(encoding="utf-8")
    assert len(reasons) == 15 and all(text.count(f"'pickup.reason.{reason}'") == 2 for reason in reasons)


def test_records_with_wrong_content_count_as_damaged(used):
    """格式對但內容不合理，也不能採用。"""
    good = used.access()
    photo_id = next(iter(good["photos"]))
    grant_id = next(iter(good["grants"]))
    for change in (
        {"grants": {}}, {"restrictions": -1}, {"intake": {"session_id": 5}}, {"photos": []},
        {"grants": good["grants"] | {grant_id: good["grants"][grant_id] | {"state": "anything"}}},
        {"grants": good["grants"] | {"extra": good["grants"][grant_id]}},
        {"photos": good["photos"] | {photo_id: good["photos"][photo_id] | {"size": "big"}}},
    ):
        config.PICKUP_ACCESS_FILE.write_text(json.dumps(good | change))
        assert pickup_access._read_access(config.PICKUP_ACCESS_FILE) == (pickup_recovery.DAMAGED, None), change
    guard = json.loads((used.private / GUARD).read_text())
    for change in ({"state": "open"}, {"restrictions": "1"}, {"intake": []}, {"format": 0}):
        private_dir.replace_file(GUARD, json.dumps(guard | change).encode(), "x")
        with pytest.raises(pickup_records.DamagedError):
            pickup_records.read_guard()


def test_history_written_piece_by_piece_reads_back_the_same(shop):
    shop.restart()
    ledger = pickup_records.Ledger.new(complete=True)
    for step in ([], [ledger.entry("ABC234", pickup_records.REOPENED, "p1")], [], [ledger.entry("ABC235", pickup_records.ENDED)],
                 [ledger.entry("ABC234", pickup_records.ENDED, "p1", "0" * 64)], [ledger.entry(f"ABD{i}", pickup_records.DELETED) for i in range(1200)]):
        ledger = ledger.with_entries(step)
        pickup_records.write_ledger(ledger)
        saved = pickup_records.read_ledger()
        assert (saved.entries, saved.key, saved.complete, saved.size) == (ledger.entries, ledger.key, True, ledger.size)
    assert len(saved.entries) == 1202 and saved.find("ABC234")[0] == pickup_records.ENDED
