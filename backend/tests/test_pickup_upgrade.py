"""沒有授權紀錄的既有照片：第一次升級與資料全部遺失看起來相同，由 admin 確認一次之後才開放。"""
import itertools
import json
import logging
import os
import shutil
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from app import backup, config, file_times, main, pickup_access, pickup_codes, pickup_records
from mfa_helpers import BACKEND, fresh_totp, post
from pickup_helpers import Crash, Snapshot, name_of, open_shown, photo_of, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用
from test_mfa_login import ADMIN, STAFF, accounts, admin, staff  # noqa: F401

ACCESS, GUARD, LEDGER = "pickup_access.json", "pickup-guard.json", "pickup-ledger.json"
PICKUP = config.API_ADMIN_PICKUP_ROUTE
OLD = {name_of(0): "ABC234", name_of(1): "DEF567", name_of(2): "GHJ89KLM"}
REWRITTEN = {  # 同樣的內容經過其他程式讀出再寫回：結尾的記號不見了
    "compact": lambda codes: json.dumps(codes, separators=(",", ":")),
    "pretty": lambda codes: json.dumps(codes, indent=2, sort_keys=True) + "\n",
    "windows": lambda codes: json.dumps(codes, indent=4).replace("\n", "\r\n") + "\r\n",
}


@pytest.fixture
def waiting(shop):  # noqa: F811
    """舊版的資料第一次用這一版啟動，還沒有確認。"""
    shop.upgrade_from(OLD)
    shop.restart()
    return shop


@pytest.fixture
def used(shop):  # noqa: F811
    """升級、確認過，而且停用過一個取件碼。"""
    shop.upgraded_from(OLD)
    pickup_codes.forget_codes([name_of(2)], pickup_access.REPLACED)
    return shop


def _lose(shop, names):  # noqa: F811
    for name in names:
        (config.PICKUP_ACCESS_FILE if name == ACCESS else shop.private / name).unlink()


def _paused(shop):  # noqa: F811
    """每一張都還有原本的取件碼，但都不能取件，新照片也一樣。"""
    return not any(shop.usable(code) for code in OLD.values()) and not pickup_access.intake_open()


def _is_waiting(shop):  # noqa: F811
    status = pickup_access.status()
    return _paused(shop) and status["upgrade"] is not None and shop.codes_file() == OLD \
        and {name: shop.record(name)["code"] for name in OLD} == OLD


# ── 四種來源 ───────────────────────────────────────────────

def test_new_install_needs_no_confirmation(shop):  # noqa: F811
    for _ in range(2):
        shop.restart()
        assert pickup_access.status()["upgrade"] is None and pickup_access.intake_open() and pickup_access.history_complete()
    assert shop.usable(shop.take(name_of(0)))


def test_old_install_without_any_photo_needs_no_confirmation(shop):  # noqa: F811
    config.PHOTO_CODES_FILE.write_text("{}", encoding="utf-8")
    shop.restart()
    assert pickup_access.status()["upgrade"] is None and shop.usable(shop.take(name_of(0)))


def test_first_upgrade_keeps_every_code_and_opens_after_one_confirmation(waiting):
    for _ in range(3):  # 重新啟動多少次都仍在等待，畫面上的識別也不變
        token = pickup_access.status()["upgrade"]["token"]
        waiting.restart()
        assert _is_waiting(waiting) and pickup_access.status()["upgrade"] == {"count": 3, "token": token}
    assert pickup_access.status()["openable"] == 0  # 「全部開放」不包含這些照片
    assert waiting.confirm_upgrade() == 3
    for _ in range(2):
        assert all(pickup_access.locate(code) == config.INCOMING_DIR / name for name, code in OLD.items())
        assert waiting.codes_file() == OLD and pickup_access.status()["upgrade"] is None
        assert pickup_access.intake_open() and pickup_access.history_complete()
        waiting.restart()
    assert len(waiting.take(name_of(9))) == 6
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.confirm_upgrade(token)  # 一次就好，之後不能再用


def test_photos_without_a_codes_file_also_wait(shop):  # noqa: F811
    shop.photo(name_of(0))
    shop.restart()
    code = shop.record(name_of(0))["code"]
    assert not shop.usable(code) and pickup_access.status()["upgrade"]["count"] == 1
    shop.restart()
    assert shop.confirm_upgrade() == 1 and shop.usable(code)


@pytest.mark.parametrize("rewrite", REWRITTEN.values(), ids=REWRITTEN)
@pytest.mark.parametrize("folder", [False, True])
def test_losing_every_record_after_the_codes_file_was_rewritten_opens_nothing(used, rewrite, folder):
    """記號不見時分不出遺失與升級：不能因此恢復不限期限，停用過的碼也不能自己回來。"""
    config.PHOTO_CODES_FILE.write_bytes(rewrite(OLD).encode())
    shutil.rmtree(used.private) if folder else _lose(used, [GUARD, LEDGER])
    config.PICKUP_ACCESS_FILE.unlink()
    for _ in range(2):
        used.restart()
        assert _is_waiting(used) and not pickup_access.history_complete()


@pytest.mark.parametrize("rewrite", REWRITTEN.values(), ids=REWRITTEN)
def test_rewriting_the_codes_file_alone_changes_nothing(used, rewrite):
    config.PHOTO_CODES_FILE.write_bytes(rewrite(used.codes_file()).encode())
    used.restart()
    assert pickup_access.status()["upgrade"] is None and used.usable("ABC234") and not used.usable("GHJ89KLM")


def test_known_loss_is_not_offered_as_a_first_upgrade(used):
    """記號還在就知道用過：走一般的開放，不提供「第一次升級」。"""
    _lose(used, [ACCESS, GUARD, LEDGER])
    used.restart()
    status = pickup_access.status()
    assert _paused(used) and status["upgrade"] is None and status["openable"] == 3 and status["reasons"] == {"data-lost": 3}
    assert used.record(name_of(2))["code"] != "GHJ89KLM"  # 停用過的碼不會回來，這張是新的碼


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("lost", [names for size in (1, 2, 3) for names in itertools.combinations((ACCESS, GUARD, LEDGER), size)],
                         ids="+".join)
def test_no_combination_of_missing_records_opens_a_photo(used, lost, marked):
    if not marked:
        config.PHOTO_CODES_FILE.write_text(json.dumps(OLD), encoding="utf-8")
    _lose(used, lost)
    for _ in range(2):
        used.restart()
        assert not used.usable("GHJ89KLM")
        if lost == (LEDGER,):  # 授權檔與確認紀錄一致，仍能證明是最新的
            assert used.usable("ABC234") and not pickup_access.history_complete()
        else:
            assert not used.usable("ABC234") and not used.usable("DEF567")
        assert (pickup_access.status()["upgrade"] is not None) is (len(lost) == 3 and not marked)


# ── 確認 ───────────────────────────────────────────────────

def test_confirmation_interrupted_at_every_write(waiting, writes):  # noqa: F811
    before = Snapshot(waiting)
    writes.start()
    waiting.confirm_upgrade()
    order = list(writes.log)
    assert order == [ACCESS, GUARD, "photo_codes.json", LEDGER]
    for index, when in itertools.product(range(1, len(order) + 1), ("before", "after")):
        before.restore()
        writes.start()
        waiting.restart()
        writes.start((index, when))
        with pytest.raises(Crash):
            waiting.confirm_upgrade()
        writes.start()
        waiting.restart()
        done = index > 2 or (index, when) == (2, "after")  # 確認紀錄寫入之後才算數
        if not done:
            assert _is_waiting(waiting), (index, when)
            waiting.restart()
            assert _is_waiting(waiting) and waiting.confirm_upgrade() == 3
        for _ in range(2):
            assert all(waiting.usable(code) for code in OLD.values()), (index, when)
            assert waiting.codes_file() == OLD and pickup_access.history_complete() and pickup_access.intake_open()
            waiting.restart()


@pytest.mark.parametrize("name", [ACCESS, GUARD])
def test_confirmation_that_cannot_be_saved_opens_nothing(waiting, writes, name):  # noqa: F811
    writes.broken = {name}
    with pytest.raises(OSError):
        waiting.confirm_upgrade()
    assert _is_waiting(waiting)
    writes.broken = set()
    waiting.restart()
    assert _is_waiting(waiting) and waiting.confirm_upgrade() == 3
    waiting.restart()
    assert all(waiting.usable(code) for code in OLD.values())


def test_history_that_cannot_be_updated_is_finished_at_the_next_start(waiting, writes):  # noqa: F811
    writes.broken = {LEDGER}
    waiting.confirm_upgrade()
    assert all(waiting.usable(code) for code in OLD.values()) and not pickup_access.history_complete()
    writes.broken = set()
    waiting.restart()
    assert pickup_access.history_complete() and pickup_records.read_ledger().complete


def test_records_that_cannot_be_created_leave_everything_paused_and_unchanged(shop, writes):  # noqa: F811
    shop.upgrade_from(OLD)
    before = config.PHOTO_CODES_FILE.read_bytes()
    writes.broken = {GUARD}
    shop.restart()
    assert _is_waiting(shop) and config.PHOTO_CODES_FILE.read_bytes() == before
    writes.broken = set()
    shop.restart()
    assert _is_waiting(shop) and shop.confirm_upgrade() == 3


def test_later_reopening_that_is_interrupted_does_not_ask_about_the_upgrade_again(waiting, writes):  # noqa: F811
    waiting.confirm_upgrade()
    data = pickup_access._data.copy()
    data.hold(data.current(name_of(0))[1], "restored")
    pickup_access._save_tighter(data, [], [name_of(0)])
    writes.start((2, "before"))
    with pytest.raises(Crash):
        open_shown()
    writes.start()
    waiting.restart()
    assert waiting.record(name_of(0))["reason"] == "unconfirmed" and pickup_access.status()["upgrade"] is None
    assert waiting.usable("DEF567") and pickup_access.intake_open()


def test_confirmation_covers_only_what_the_admin_saw(waiting):
    seen = pickup_access.status()["upgrade"]["token"]
    waiting.take(name_of(5))
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.confirm_upgrade(seen)
    assert not any(waiting.usable(code) for code in OLD.values())
    waiting.overwrite(name_of(1), b"somebody else")
    waiting.check()
    assert waiting.confirm_upgrade() == 3  # 兩張舊的與一張新的；檔案被換掉的要另外看過
    assert waiting.usable("ABC234") and not waiting.usable("DEF567") and pickup_access.photo_state(name_of(1))["pickup"] == "changed"


def test_admin_who_is_not_sure_can_open_one_photo_at_a_time(waiting):
    assert open_shown([name_of(0)]) == 1
    pickup_access.set_unlimited_intake(pickup_access.intake_version())  # 新照片先照常，舊的繼續等
    assert waiting.usable("ABC234") and not waiting.usable("DEF567") and waiting.usable(waiting.take(name_of(6)))
    waiting.restart()
    assert waiting.usable("ABC234") and not waiting.usable("DEF567") and pickup_access.status()["upgrade"]["count"] == 2
    open_shown([name_of(1)])
    open_shown([name_of(2)])
    assert pickup_access.status()["upgrade"] is None and not pickup_access.history_complete()  # 沒有說過是第一次升級


# ── 等待期間 ───────────────────────────────────────────────

def test_photos_received_while_waiting_are_kept_and_open_together(waiting):
    code = waiting.take(name_of(7), b"new photo")
    waiting.photo(name_of(8), photo_of(b"dropped while stopped"))
    waiting.restart()
    assert (config.INCOMING_DIR / name_of(7)).read_bytes() == b"new photo" and not waiting.usable(code)
    late = waiting.record(name_of(8))["code"]
    assert waiting.confirm_upgrade() == 5 and waiting.usable(code) and waiting.usable(late)


def test_deleting_a_photo_while_waiting_keeps_the_other_codes(waiting):
    (config.INCOMING_DIR / name_of(0)).unlink()
    pickup_codes.forget_codes([name_of(0)])
    assert waiting.codes_file() == {name: code for name, code in OLD.items() if name != name_of(0)}
    waiting.restart()
    assert waiting.confirm_upgrade() == 2 and not waiting.usable("ABC234") and pickup_access.code_used("ABC234")


def test_going_back_to_the_old_version_before_confirming_loses_no_code(waiting):
    codes = json.loads(config.PHOTO_CODES_FILE.read_text(encoding="utf-8"))
    assert codes == OLD  # 舊版讀到的和升級前相同，不會重新發碼
    waiting.photo(name_of(5))
    config.PHOTO_CODES_FILE.write_text(json.dumps(codes | {name_of(5): "PRVN22"}), encoding="utf-8")
    waiting.restart()
    assert waiting.confirm_upgrade() == 4 and waiting.usable("PRVN22") and all(waiting.usable(code) for code in OLD.values())


@pytest.mark.parametrize("lost, reason", [((ACCESS,), "data-lost"), ((GUARD,), "guard-lost"), ((ACCESS, GUARD), "data-lost")])
def test_losing_a_record_while_waiting_is_a_loss_not_an_upgrade(waiting, lost, reason):
    _lose(waiting, lost)
    waiting.restart()
    assert _paused(waiting) or lost == (ACCESS,)
    assert pickup_access.status()["upgrade"] is None and pickup_access.status()["reasons"] == {reason: 3}
    assert {name: waiting.record(name)["code"] for name in OLD} == OLD and open_shown() == 3
    assert all(waiting.usable(code) for code in OLD.values())


def test_copy_from_before_the_confirmation_cannot_be_confirmed_again(waiting):
    older = config.PICKUP_ACCESS_FILE.read_bytes()
    waiting.confirm_upgrade()
    pickup_codes.forget_codes([name_of(2)], pickup_access.REPLACED)
    config.PICKUP_ACCESS_FILE.write_bytes(older)
    waiting.restart()
    status = pickup_access.status()
    assert not any(waiting.usable(code) for code in OLD.values()) and status["upgrade"] is None and status["reasons"]["stale"] == 2
    open_shown()
    assert waiting.usable("ABC234") and not waiting.usable("GHJ89KLM")


def test_history_lost_while_waiting_stays_incomplete_after_the_confirmation(waiting):
    pickup_codes.forget_codes([name_of(0)])
    _lose(waiting, [LEDGER])
    waiting.restart()
    waiting.confirm_upgrade()
    waiting.restart()
    assert not pickup_access.history_complete()


def test_restoring_a_backup_while_waiting_uses_the_normal_confirmation(waiting):
    backup.create_backup(waiting.root / "b.zip", config.STORAGE_DIR)
    backup.restore_backup(waiting.root / "b.zip", config.STORAGE_DIR)
    waiting.restart()
    status = pickup_access.status()
    assert _paused(waiting) and status["upgrade"] is None and status["reasons"] == {"restored": 3}
    assert open_shown() == 3 and all(waiting.usable(code) for code in OLD.values())


def test_clearing_everything_while_waiting_starts_fresh(waiting):
    pickup_access.clear()
    waiting.restart()
    assert pickup_access.status()["upgrade"] is None and all(pickup_access.code_used(code) for code in OLD.values())


def test_records_written_before_this_check_existed_are_accepted(used):
    records = {key: value for key, value in used.access().items() if key != "upgrade"}
    config.PICKUP_ACCESS_FILE.write_text(json.dumps(records), encoding="utf-8")
    used.restart()
    assert used.usable("ABC234") and pickup_access.status()["upgrade"] is None


# ── 後台 API ───────────────────────────────────────────────

def test_only_admin_with_password_and_a_new_code_can_confirm(waiting, admin, staff):  # noqa: F811
    """登入、兩步驟驗證與查看狀態都不受取件暫停影響；確認要 admin、密碼與新的驗證碼。"""
    shown = admin.get(f"{PICKUP}/status").json()["upgrade"]
    assert shown["count"] == 3 and staff.get(f"{PICKUP}/status").json()["upgrade"] == shown
    unlimited = {"terms": {"unlimited": True}}
    url, body = f"{PICKUP}/upgrade", {"token": shown["token"], **unlimited}
    assert post(staff, url, **body, password=STAFF).status_code == 403
    assert post(admin, url, **body).status_code == 422
    assert post(admin, url, **body, password=ADMIN).json()["reason"] == "step_up_required"
    assert not post(admin, url, **body, password="wrong", code=fresh_totp("admin", admin.secret)).is_success
    assert post(admin, url, token="0" * 32, password=ADMIN, code="000000").status_code == 409
    assert _is_waiting(waiting)
    (config.INCOMING_DIR / name_of(0)).unlink()  # 等待期間刪掉的照片不會跟著開放
    pickup_codes.forget_codes([name_of(0)])
    body = {"token": pickup_access.status()["upgrade"]["token"], **unlimited}
    guest = TestClient(main.app, headers={"ngrok-skip-browser-warning": "1"})
    assert guest.get("/download/DEF567").status_code == 404
    done = post(admin, url, **body, password=ADMIN, code=fresh_totp("admin", admin.secret))
    assert (done.status_code, done.json()) == (200, {"opened": 2})
    assert guest.get("/download/DEF567").status_code == 200 and guest.get("/download/ABC234").status_code == 404
    assert post(admin, url, **body, password=ADMIN, code=fresh_totp("admin", admin.secret)).status_code == 409


# ── 改變時間能不能用 ────────────────────────────────────────

def test_change_time_works_on_the_disk_of_the_tests(tmp_path):
    assert file_times.works_in(tmp_path) is True and not list(tmp_path.iterdir())
    assert file_times.works_in(tmp_path / "missing") is None
    for folder, code, word in ((tmp_path, 0, "OK"), (tmp_path / "missing", 1, "CANNOT CHECK")):  # 部署文件寫的指令，非中文視窗也能執行
        done = subprocess.run([sys.executable, "-m", "app.file_times", str(folder)], cwd=BACKEND, capture_output=True, text=True,
                              env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}, check=False)
        assert done.returncode == code and done.stdout.startswith(word), done.stderr


@pytest.mark.parametrize("answer", [lambda path, info: 0, lambda path, info: info.st_mtime_ns], ids=["always-zero", "follows-mtime"])
def test_disk_without_a_change_time_is_reported_once_and_pickup_goes_on(shop, monkeypatch, caplog, answer):  # noqa: F811
    monkeypatch.setattr(file_times, "changed_at", answer)
    pickup_access.check_change_time()
    shop.restart()
    code = shop.take(name_of(0))
    for _ in range(20):
        assert pickup_codes.lookup_code(code) == name_of(0)
    shop.overwrite(name_of(0), b"somebody else")  # 大小或修改時間不同的替換仍然看得出來
    assert pickup_codes.lookup_code(code) is None
    assert pickup_access.status()["change_time"] is False
    assert len([record for record in caplog.records if record.levelno == logging.WARNING and "改變時間" in record.getMessage()]) == 1


def test_folder_that_cannot_be_checked_is_not_called_unsupported(shop, monkeypatch):  # noqa: F811
    monkeypatch.setattr(file_times, "works_in", lambda folder: None)
    pickup_access.check_change_time()
    assert pickup_access.status()["change_time"] is None
