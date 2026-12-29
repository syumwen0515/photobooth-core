"""取件的檔案與紀錄能證明到什麼程度：照片內容、首次遷移與資料遺失的分辨、歷史取件碼是否完整。"""
import asyncio
import io
import json
import os
import shutil
import threading
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import backup, config, file_times, main, pickup_access, pickup_codes, pickup_records, thumbnails
from pickup_helpers import name_of, open_shown, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用

GUARD, LEDGER = "pickup-guard.json", "pickup-ledger.json"
OLD = {name_of(0): "ABC234", name_of(1): "DEF567"}
MARK = config.PICKUP_CODES_MARK.encode()


def _jpeg(color: str, size: int = 4000) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, "JPEG")
    return buffer.getvalue().ljust(size, b"\0")


@pytest.fixture
def photo(shop):  # noqa: F811
    shop.restart()
    shop.name = name_of(0)
    shop.code = shop.take(shop.name, _jpeg("teal"))
    pickup_codes._pickup_fail_log.clear()
    pickup_codes._pickup_blocked_until.clear()
    yield shop
    pickup_codes._pickup_fail_log.clear()


def _client() -> TestClient:
    return TestClient(main.app, headers={"ngrok-skip-browser-warning": "1"})


def _changed(shop, name):  # noqa: F811
    return shop.record(name)["photo"].get("changed")


# ── 照片內容 ───────────────────────────────────────────────

def test_change_time_notices_what_the_size_and_modification_time_hide(tmp_path):
    path = tmp_path / "照片 1.jpg"
    path.write_bytes(b"first")
    before, first = path.stat(), file_times.changed_at(path, path.stat())
    assert file_times.changed_at(path, path.stat()) == first
    path.read_bytes()
    assert file_times.changed_at(path, path.stat()) == first  # 只是讀取不算
    time.sleep(0.03)
    path.write_bytes(b"other")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_mtime_ns == before.st_mtime_ns and file_times.changed_at(path, path.stat()) > first


@pytest.mark.parametrize("entry", ["/download/{}", "/api/photo/{}", "/api/photo/{}/thumb", "LINE"])
def test_photo_swapped_with_the_same_size_and_time_is_refused_everywhere(photo, entry):
    with _client() as client:
        assert client.get(f"/api/photo/{photo.code}/thumb").status_code == 200  # 舊縮圖已經在快取
        photo.swap_quietly(photo.name, _jpeg("red"))
        assert pickup_access.locate(photo.code) is None  # 還沒核對之前就已經領不到
        if entry == "LINE":
            assert pickup_codes.lookup_code(photo.code) is None
        else:
            assert client.get(entry.format(photo.code)).status_code == 404
        assert _changed(photo, photo.name)["sha256"] != photo.record(photo.name)["photo"]["sha256"]
        assert not list(config.THUMB_DIR.glob(f"{photo.name}*"))
        for path in ("/download/{}", "/api/photo/{}", "/api/photo/{}/thumb"):
            assert client.get(path.format(photo.code)).status_code == 404
    assert pickup_codes.lookup_code(photo.code) is None
    photo.restart()
    assert not photo.usable(photo.code) and pickup_access.photo_state(photo.name)["pickup"] == "changed"


@pytest.mark.parametrize("entry", ["/download/{}", "/api/photo/{}", "/api/photo/{}/thumb", "LINE"])
def test_same_content_with_a_new_change_time_is_still_the_same_photo(photo, entry):
    """備份、防毒或複製工具動過檔案：核對一次內容就照常取件，不必等背景檢查，也不需要 admin。"""
    before = photo.record(photo.name)
    photo.swap_quietly(photo.name, _jpeg("teal"))
    if entry == "LINE":
        assert pickup_codes.lookup_code(photo.code) == photo.name
    else:
        with _client() as client:
            assert client.get(entry.format(photo.code)).status_code == 200
    after = photo.record(photo.name)
    assert [after[key] for key in ("photo_id", "grant_id", "code", "version")] == [before[key] for key in ("photo_id", "grant_id", "code", "version")]
    assert photo.usable(photo.code) and pickup_access.needs_check(photo.code) is None
    photo.restart()
    assert photo.usable(photo.code)


def test_old_photo_without_a_hash_is_paused_by_any_change(shop):  # noqa: F811
    """沒有雜湊就沒有可以比對的內容，即使內容其實沒變也不自動恢復。"""
    shop.upgrade_from(OLD)
    shop.restart()
    name, code = name_of(0), OLD[name_of(0)]
    shop.swap_quietly(name, (config.INCOMING_DIR / name).read_bytes())
    assert pickup_codes.lookup_code(code) is None and _changed(shop, name)
    assert pickup_codes.lookup_code(OLD[name_of(1)]) == name_of(1)


@pytest.mark.skipif(os.name == "nt", reason="Windows 的資料夾清單沒有改變時間，由取件當下的核對發現")
def test_background_check_finds_a_quiet_swap(photo):
    photo.swap_quietly(photo.name, _jpeg("red"))
    photo.check()
    assert _changed(photo, photo.name)


@pytest.mark.parametrize("state", ["held", "revoked", "expired"])
def test_checking_the_content_never_reopens_a_closed_grant(photo, state):
    data = pickup_access._data.copy()
    data.change_grant(data.current(photo.name)[1], state=state, reason="restored" if state == "held" else None)
    pickup_access._save_tighter(data, [], [photo.name])
    photo.swap_quietly(photo.name, _jpeg("teal"))
    assert pickup_access.needs_check(photo.code) is None  # 不能取件的碼不值得讀檔
    assert pickup_codes.lookup_code(photo.code) is None
    photo.check()
    assert not photo.usable(photo.code) and photo.record(photo.name)["state"] == state


def test_confirmation_does_not_cover_a_quiet_swap_after_the_admin_looked(photo):
    photo.overwrite(photo.name, _jpeg("red"))
    photo.check()
    seen = pickup_access.revision(photo.name)
    photo.swap_quietly(photo.name, _jpeg("blue"))
    for confirm in (pickup_access.keep_changed_photo, pickup_codes.replace_changed):
        with pytest.raises(pickup_access.ChangedError):
            confirm(photo.name, seen)
    photo.check()
    assert pickup_access.revision(photo.name) != seen
    pickup_access.keep_changed_photo(photo.name, pickup_access.revision(photo.name))
    assert photo.usable(photo.code)
    photo.swap_quietly(photo.name, _jpeg("red"))  # 確認之後又換掉：確認的是藍色那一張
    assert pickup_codes.lookup_code(photo.code) is None and _changed(photo, photo.name)


def test_thumbnail_of_a_file_that_was_there_in_between_is_not_kept(photo):
    """換掉、有人產生縮圖、又換回來：內容相同所以恢復取件，但縮圖可能是中間那一張。"""
    thumb = config.THUMB_DIR / f"{photo.name}.thumb.webp"
    photo.swap_quietly(photo.name, _jpeg("red"))
    asyncio.run(thumbnails.ensure_photo_thumb(thumb, config.INCOMING_DIR / photo.name, "WEBP"))
    assert thumb.exists()
    photo.swap_quietly(photo.name, _jpeg("teal"))
    assert pickup_codes.lookup_code(photo.code) == photo.name and not thumb.exists()


def test_requests_for_one_photo_share_a_single_read_off_the_event_loop(photo, monkeypatch):
    real, reads, release = pickup_access._hash_file, [], threading.Event()

    def slow(path):
        reads.append(threading.current_thread().name)
        assert release.wait(10)
        return real(path)

    monkeypatch.setattr(pickup_access, "_hash_file", slow)
    photo.swap_quietly(photo.name, _jpeg("teal"))

    async def many():
        waiting = [asyncio.create_task(pickup_codes.check_photo(photo.code)) for _ in range(20)]
        await asyncio.sleep(0.05)  # 事件迴圈沒有被讀檔卡住
        waiting[0].cancel()  # 客人離線：其他人照常等到結果，離線的請求也等讀檔做完才結束
        await asyncio.sleep(0.05)
        assert not waiting[0].done()
        release.set()
        return await asyncio.gather(*waiting, return_exceptions=True)

    results = asyncio.run(many())
    assert isinstance(results[0], asyncio.CancelledError) and results[1:] == [None] * 19
    assert len(reads) == 1 and reads[0].startswith("pickup-check") and photo.usable(photo.code)
    assert not pickup_codes._rechecks


def test_file_that_keeps_changing_is_not_read_for_every_request(photo, monkeypatch):
    real, reads = pickup_access._hash_file, []
    monkeypatch.setattr(pickup_access, "_hash_file", lambda path: reads.append(path) or real(path))
    for _ in range(4):
        photo.swap_quietly(photo.name, _jpeg("teal"))
        pickup_codes.lookup_code(photo.code)
    assert len(reads) == 1 and pickup_access.locate(photo.code) is None
    monkeypatch.setattr(config, "PICKUP_RECHECK_SECONDS", 0)
    assert pickup_codes.lookup_code(photo.code) == photo.name


def test_unchanged_photo_and_unknown_code_never_read_a_file(photo, monkeypatch):
    monkeypatch.setattr(pickup_access, "check_now", lambda code: pytest.fail("不應該讀檔"))
    assert pickup_codes.lookup_code(photo.code) == photo.name and pickup_codes.lookup_code("ZZZZ99") is None
    asyncio.run(pickup_codes.check_photo("ZZZZ99"))
    asyncio.run(pickup_codes.check_photo(None))


def test_result_that_cannot_be_saved_keeps_a_swapped_photo_closed(photo, writes):  # noqa: F811
    photo.swap_quietly(photo.name, _jpeg("red"))
    writes.broken = {"pickup_access.json", GUARD, LEDGER}
    assert pickup_codes.lookup_code(photo.code) is None
    writes.broken = set()
    assert pickup_codes.lookup_code(photo.code) is None and pickup_access.retry_save()
    photo.restart()
    assert pickup_codes.lookup_code(photo.code) is None


# ── 首次遷移，或資料全部遺失 ───────────────────────────────────

def _lose_records(shop, *, folder=False):  # noqa: F811
    config.PICKUP_ACCESS_FILE.unlink()
    if folder:
        shutil.rmtree(shop.private)
    else:
        for name in (GUARD, LEDGER):
            (shop.private / name).unlink()


@pytest.fixture
def used(shop):  # noqa: F811
    shop.upgrade_from(OLD)
    shop.restart()
    return shop


def test_codes_file_written_here_is_still_readable_by_the_old_version(used):
    raw = config.PHOTO_CODES_FILE.read_bytes()
    assert raw.endswith(MARK) and json.loads(raw) == OLD  # 舊版用 json.loads 讀取，結尾空白不影響
    assert not set(config.PICKUP_CODES_MARK) & set("\r\n")  # Windows 寫文字檔時會改寫換行，讀回來就認不出來


@pytest.mark.parametrize("folder", [False, True])
def test_losing_every_record_is_not_taken_for_a_first_upgrade(used, folder):
    pickup_codes.forget_codes([name_of(1)], pickup_access.REPLACED)
    _lose_records(used, folder=folder)
    for _ in range(2):
        used.restart()
        assert not used.usable(OLD[name_of(0)]) and used.record(name_of(0))["state"] == "held"
        assert not used.usable(OLD[name_of(1)])
        assert not pickup_access.intake_open() and not pickup_access.history_complete()
    # admin 確認一次之後，沿用原本的取件碼
    assert open_shown([name_of(0)]) == 1
    pickup_access.set_unlimited_intake()
    used.restart()
    assert used.usable(OLD[name_of(0)]) and used.usable(used.take(name_of(5)))
    assert not pickup_access.history_complete()


def test_every_later_write_keeps_the_proof(used):
    steps = (lambda: used.take(name_of(3)), lambda: pickup_codes.forget_codes([name_of(3)]), used.restart,
             lambda: pickup_codes.load_photo_codes())
    for step in steps:
        step()
        assert config.PHOTO_CODES_FILE.read_bytes().endswith(MARK)


def test_upgraded_host_gets_the_proof_at_the_next_start(used):
    """在加入這個記號之前就遷移過的主機。"""
    config.PHOTO_CODES_FILE.write_text(json.dumps(OLD), encoding="utf-8")
    used.restart()
    assert config.PHOTO_CODES_FILE.read_bytes().endswith(MARK) and all(used.usable(code) for code in OLD.values())


def test_losing_the_codes_file_too_gives_new_codes_only(used):
    _lose_records(used)
    config.PHOTO_CODES_FILE.unlink()
    used.restart()
    assert not any(used.usable(code) for code in OLD.values())
    assert not set(OLD.values()) & {grant["code"] for grant in pickup_access._data.grants.values()}


def test_storage_copied_to_a_new_host_without_the_protected_folder_is_paused(used):
    shutil.rmtree(used.private)  # 只搬 storage：受保護資料夾不在備份裡，也不該一起複製
    used.restart()
    assert not any(used.usable(code) for code in OLD.values()) and not pickup_access.history_complete()


# ── 歷史取件碼是否完整 ─────────────────────────────────────────

def test_history_older_than_the_missing_guard_is_not_called_complete(used):
    """只剩歷史紀錄、沒有確認紀錄可以核對筆數：可能是較早的副本。"""
    older = (used.private / LEDGER).read_bytes()
    pickup_codes.forget_codes([name_of(0)])
    (used.private / LEDGER).write_bytes(older)
    (used.private / GUARD).unlink()
    for _ in range(2):
        used.restart()
        assert not pickup_access.history_complete()


def test_incomplete_history_stays_incomplete_after_reset_restart_and_recovery(used):
    (used.private / LEDGER).unlink()
    used.restart()
    assert not pickup_access.history_complete()
    pickup_codes.forget_codes([name_of(0)])
    pickup_access.clear()
    used.restart()
    assert not pickup_access.history_complete() and len(used.take(name_of(6))) == 8
    config.PICKUP_ACCESS_FILE.unlink()
    used.restart()
    assert not pickup_access.history_complete()


def test_complete_history_survives_restart_and_reset(used):
    pickup_codes.forget_codes([name_of(0)])
    used.restart()
    pickup_access.clear()
    used.restart()
    assert pickup_access.history_complete() and all(pickup_access.code_used(code) for code in OLD.values())


def test_restoring_the_own_backup_keeps_the_history_complete(used):
    backup.create_backup(used.root / "own.zip", config.STORAGE_DIR)
    pickup_codes.forget_codes([name_of(0)])
    backup.restore_backup(used.root / "own.zip", config.STORAGE_DIR)
    used.restart()
    assert pickup_access.history_complete() and pickup_access.code_used(OLD[name_of(0)])


@pytest.mark.parametrize("fresh", [False, True])
def test_restoring_on_another_host_says_the_history_is_incomplete(used, fresh):
    """原主機刪除過的取件碼只記在它自己的受保護資料夾，這裡不可能知道。"""
    backup.create_backup(used.root / "other.zip", config.STORAGE_DIR)
    shutil.rmtree(used.private)
    shutil.rmtree(config.STORAGE_DIR)
    config.INCOMING_DIR.mkdir(parents=True)
    used.restart()
    if not fresh:
        used.take(name_of(7))
        assert pickup_access.history_complete()
    backup.restore_backup(used.root / "other.zip", config.STORAGE_DIR)
    for _ in range(2):
        used.restart()
        assert not pickup_access.history_complete() and pickup_records.read_ledger().complete is False
    assert not any(used.usable(code) for code in OLD.values()) and len(pickup_codes._unused_code(pickup_access._data)) == 8


def test_admin_can_tell_nearly_full_from_full(used, monkeypatch):
    size = (used.private / LEDGER).stat().st_size

    def shown():
        status = pickup_access.status()
        return status["history_complete"], status["history_warning"], status["history_full"]

    assert shown() == (True, False, False)
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", int(size / 0.85) + config.PICKUP_LEDGER_ENTRY_BYTES)
    monkeypatch.setattr(config, "PICKUP_LEDGER_WARN_RATIO", 0.1)
    assert shown() == (True, True, False) and pickup_access.status()["history_count"] == len(pickup_access._ledger.entries)
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", size + 10)
    assert shown() == (True, True, True)  # 滿了，但還沒有遺失任何紀錄
    pickup_codes.forget_codes([name_of(0)])
    assert shown() == (False, True, True) and not used.usable(OLD[name_of(0)])
    # 提高上限之後：警告解除、可以繼續記錄，但已經遺失過就一直是不完整
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", 1024 * 1024)
    used.restart()
    pickup_codes.forget_codes([name_of(1)])
    assert shown() == (False, False, False) and pickup_access.code_used(OLD[name_of(1)])


def test_one_history_record_is_never_larger_than_the_reserved_space():
    ledger = pickup_records.Ledger.new(complete=True)
    one, two = (ledger.with_entries([ledger.entry(code, reason, "0" * 32, "f" * 64) for code in codes])
                for reason in pickup_records._REASONS for codes in (("A",), ("A", "B")) if reason == max(pickup_records._REASONS, key=len))
    assert len(two.encode()) - len(one.encode()) <= config.PICKUP_LEDGER_ENTRY_BYTES
