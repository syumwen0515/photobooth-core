"""停用與補發取件碼：立刻生效、不能恢復、中斷與保存失敗、並行、還原與重置，以及 API 的權限與再次驗證。"""
import asyncio
import json
import shutil
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import (
    app_state, auth, backup, config, main, mfa_tickets, photo_deletion, pickup_access, pickup_codes, pickup_data, pickup_records,
    pickup_revocation, private_dir, realtime, site_settings, step_up,
)
from mfa_helpers import fresh_totp, grant, post
from pickup_helpers import Crash, Snapshot, name_of, open_shown, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用
from race_helpers import Gate, interrupt
from test_mfa_login import ADMIN, STAFF, _sign_in, accounts, admin, staff  # noqa: F401
from test_pickup_admin import PICKUP, _forget_attempts, _jpeg, _line, _public, desk  # noqa: F401

A, B, C = (name_of(index) for index in range(3))
GUARD, LEDGER = "pickup-guard.json", "pickup-ledger.json"


def _version(name):
    return pickup_access.photo_state(name)["pickup_version"]


def _revoke(*names):
    return pickup_access.revoke({name: _version(name) for name in names})


def _reissue(name, reopening=True):
    return pickup_codes.reissue(name, _version(name), reopening)["code"]


def _usable_codes(shop, name):  # noqa: F811
    """這張照片所有出現過的取件碼裡，現在能取件的。"""
    photo_id = pickup_access._data.by_file[name]
    codes = {item["code"] for item in pickup_access._data.grants.values() if item["photo_id"] == photo_id and item["code"]}
    return {code for code in codes if shop.usable(code)}


@pytest.fixture
def used(shop):  # noqa: F811
    shop.restart()
    shop.codes = {name: shop.take(name) for name in (A, B, C)}
    return shop


# ── 停用 ───────────────────────────────────────────────────

def test_revoking_ends_only_that_code_at_once_and_keeps_the_photo(used):
    before, content = used.record(A), (config.INCOMING_DIR / A).read_bytes()
    result = _revoke(A)
    assert (result.revoked, result.already, result.problem) == (1, 0, None)
    after = used.record(A)
    for _ in range(2):
        assert not used.usable(used.codes[A]) and used.usable(used.codes[B]) and used.usable(used.codes[C])
        assert (config.INCOMING_DIR / A).read_bytes() == content
        assert used.record(A) == after and after["grant_id"] == before["grant_id"]
        assert after["code"] is None and pickup_access.code_used(used.codes[A])  # 授權檔不再有原本的碼，只在歷史紀錄留下指紋
        assert (after["state"], after["reason"]) == (pickup_data.REVOKED, pickup_data.MANUAL)
        assert A not in used.codes_file()
        used.restart()


def test_revoking_again_changes_nothing(used):
    seen = _version(A)
    pickup_access.revoke({A: seen})
    state = used.state()
    for version in (seen, _version(A)):  # 重新送出原本的要求，或在重新整理之後再做一次
        result = pickup_access.revoke({A: version})
        assert (result.revoked, result.already, result.problem) == (0, 1, None)
    assert used.state() == state


def test_batch_covers_exactly_what_was_confirmed(used):
    seen = {name: _version(name) for name in (A, B)}
    used.codes[B] = _reissue(B)  # 確認之後，其中一張已經另外處理過
    for targets in (seen, {A: seen[A], name_of(9): "x"}, {A: _version(B)}):
        with pytest.raises(pickup_access.ChangedError):
            pickup_access.revoke(targets)
        assert used.usable(used.codes[A])
    _revoke(C)
    result = pickup_access.revoke({name: _version(name) for name in (A, B, C)})
    assert (result.revoked, result.already) == (2, 1) and not any(used.usable(code) for code in used.codes.values())


def test_revoked_photo_is_not_opened_by_anything_but_a_new_code(used):
    _revoke(A)
    assert pickup_access.status()["openable"] == 0 and pickup_access.photo_state(A)["pickup_token"] is None
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.open_held([A], _version(A))
    pickup_codes.issue_code(A)
    used.restart()
    assert not used.usable(used.codes[A]) and used.record(A)["state"] == "revoked"


def test_ended_codes_are_never_given_to_another_photo(used, monkeypatch):
    _revoke(A)
    new = _reissue(B)
    offers = iter([used.codes[A], used.codes[B], new, used.codes[C], "FRESH2", used.codes[A], "FRESH3"])
    monkeypatch.setattr(pickup_codes, "_generate_code", lambda length=6: next(offers))
    assert used.take(name_of(5)) == "FRESH2" and _reissue(C) == "FRESH3"


def test_batch_with_a_photo_someone_else_revoked_changes_nothing(used):
    """確認之後，其中一張已經由別人停用：不是同一個要求重送，整批都不執行。"""
    seen = {name: _version(name) for name in (A, B)}
    _revoke(B)
    state = used.state()
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.revoke(seen)
    assert used.usable(used.codes[A]) and used.state() == state
    fresh = {name: _version(name) for name in (A, B)}
    done = pickup_access.revoke(fresh)
    assert (done.revoked, done.already, done.names) == (1, 1, [A])
    again = pickup_access.revoke({A: fresh[A]})
    assert (again.revoked, again.already, again.names) == (0, 1, [])


def test_replaced_file_changes_the_version_the_admin_saw(used):
    """看過清單之後檔案被換掉，或等待確認期間又被換掉：原本的要求都不執行。只補算雜湊、內容相同時不變。"""
    seen = {name: _version(name) for name in (A, B)}
    path = config.INCOMING_DIR / B
    path.write_bytes(path.read_bytes())  # 重新存檔，內容相同
    pickup_access.check_photos(lambda: False)
    assert _version(B) == seen[B]
    for content in (b"another guest", b"yet another guest"):
        used.overwrite(A, content)
        pickup_access.check_photos(lambda: False)
        assert _version(A) != seen[A]
        with pytest.raises(pickup_access.ChangedError):
            pickup_access.revoke(seen)
        assert used.usable(used.codes[B])
        seen[A] = _version(A)
    assert pickup_access.revoke(seen).revoked == 2


@pytest.mark.parametrize("already_changed", [False, True])
def test_file_replaced_before_the_background_check_stops_the_batch(used, already_changed):
    """確認清單之後才換掉檔案，背景還沒檢查：寫入之前自己核對。內容相同或檔案已經不在時，照樣可以停用。"""
    if already_changed:
        used.overwrite(B, b"first guest")
        pickup_access.check_photos(lambda: False)
    seen = {name: _version(name) for name in (A, B)}
    used.overwrite(B, b"another guest!")
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.revoke(seen)
    assert used.usable(used.codes[A]) and not used.usable(used.codes[B]) and pickup_access.photo_state(B)["pickup"] == "changed"
    path = config.INCOMING_DIR / A
    path.write_bytes(path.read_bytes())
    (config.INCOMING_DIR / C).unlink()
    assert pickup_access.revoke({name: _version(name) for name in (A, B, C)}).revoked == 3


@pytest.mark.parametrize("full", [False, True])
def test_correction_of_a_revoked_photo_can_be_confirmed_while_history_is_waiting(used, writes, monkeypatch, full):  # noqa: F811
    if full:
        monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", pickup_access._ledger.size + 40)
    else:
        writes.broken = {LEDGER}
    _revoke(A)
    assert pickup_access._data.to_record
    used.overwrite(A, b"retouched")
    pickup_access.check_photos(lambda: False)
    pickup_access.keep_changed_photo(A, pickup_access.revision(A))
    assert used.record(A)["state"] == "revoked" and pickup_access.photo_state(A)["pickup"] == "revoked"
    used.restart()
    assert not used.usable(used.codes[A]) and pickup_access.code_used(used.codes[A])


def test_revoked_files_that_were_deleted_keep_their_history(used):
    _revoke(A)
    new = _reissue(B)
    pickup_codes.forget_codes([A, B])
    used.restart()
    assert all(pickup_access.code_used(code) for code in (used.codes[A], used.codes[B], new))


@pytest.mark.parametrize("names", [(A,), (A, B, C)])
def test_revoking_interrupted_at_every_write(used, writes, names):  # noqa: F811
    """要嘛還沒有開始，要嘛全部停用；不會只停用一半，也不會恢復已經完成的停用。"""
    start = Snapshot(used)
    _revoke(*names)
    steps = list(writes.log)
    assert steps[0] == LEDGER and {config.PICKUP_ACCESS_FILE.name, GUARD, config.PHOTO_CODES_FILE.name} < set(steps)
    for step in range(1, len(steps) + 1):
        for when in ("before", "after"):
            start.restore()
            writes.start()
            used.restart()
            writes.start((step, when))
            with pytest.raises(Crash):
                _revoke(*names)
            writes.start()
            used.restart()
            nothing_written = (step, when) == (1, "before")
            assert [used.usable(used.codes[name]) for name in names] == [nothing_written] * len(names), (step, when)
            assert all(used.usable(code) for name, code in used.codes.items() if name not in names)
            state = used.state()
            used.restart()
            assert used.state() == state
            result = _revoke(*names)  # 再做一次就完成
            assert result.problem is None and not any(used.usable(used.codes[name]) for name in names)


@pytest.mark.parametrize("retried", ["restart", "background"])
def test_history_that_cannot_be_written_is_kept_with_the_grants(used, writes, retried):  # noqa: F811
    """歷史紀錄寫不進去：停用的碼改存在授權檔，重新啟動後仍然記得；寫得進去時補記。"""
    writes.broken = {LEDGER}
    assert _revoke(A).problem is None and not pickup_access.history_complete()
    new = _reissue(B)
    assert _usable_codes(used, B) == {new} and len(new) == 8
    ended = [used.codes[name] for name in (A, B)]
    for _ in range(2):
        used.restart()
        assert all(pickup_access.code_used(code) and not used.usable(code) for code in ended) and _usable_codes(used, B) == {new}
        assert len(used.access()["to_record"]) == 2 and not any(code in json.dumps(used.access()) for code in ended)
    writes.broken = set()
    used.restart() if retried == "restart" else pickup_access.retry_save()
    assert not pickup_access._data.to_record and all(pickup_access._ledger.find(code)[0] == "r" for code in ended)
    _revoke(C)
    used.restart()
    assert used.access()["to_record"] == [] and all(pickup_access._ledger.find(code)[0] == "r" for code in ended)


@pytest.mark.parametrize("broken", [GUARD, "pickup_access.json"])
def test_revoking_that_cannot_be_saved_still_blocks_and_says_so(used, writes, broken):  # noqa: F811
    writes.broken = {broken}
    seen = _version(A)
    result = pickup_access.revoke({A: seen})
    assert result.revoked == 1 and "無法保存" in result.problem and "重新啟動可能恢復" in result.problem
    assert not used.usable(used.codes[A]) and pickup_access.status()["unsaved"]
    again = pickup_access.revoke({A: seen})  # 還是寫不進去：重複執行也不能說已經完成
    assert (again.revoked, again.already) == (0, 1) and again.problem
    writes.broken = set()
    assert pickup_access.revoke({A: seen}).problem is None and not pickup_access.status()["unsaved"]
    used.restart()
    assert not used.usable(used.codes[A]) and pickup_access.code_used(used.codes[A])


# ── 補發 ───────────────────────────────────────────────────

def test_reissue_replaces_the_code_and_nothing_else(used):
    before, content = used.record(A), (config.INCOMING_DIR / A).read_bytes()
    new = _reissue(A, reopening=False)
    for _ in range(2):
        after = used.record(A)
        assert after["photo_id"] == before["photo_id"] and after["photo"] == before["photo"]
        assert after["grant_id"] != before["grant_id"] and after["replaces"] == before["grant_id"]
        assert (after["code"], after["session_id"], after["until"]) == (new, before["session_id"], before["until"])
        old = pickup_access._data.grants[before["grant_id"]]
        assert (old["state"], old["reason"], old["code"]) == (pickup_data.REVOKED, pickup_data.REISSUED, None)
        assert not used.usable(before["code"]) and pickup_access.code_used(before["code"])
        assert _usable_codes(used, A) == {new} and used.codes_file()[A] == new
        assert (config.INCOMING_DIR / A).read_bytes() == content
        used.restart()


@pytest.mark.parametrize("ended", ["revoked", "held"])
def test_reopening_needs_its_own_verification(used, ended):
    if ended == "revoked":
        _revoke(A)
    else:
        data = pickup_access._data.copy()
        data.hold(data.current(A)[1], "restored")
        pickup_access._save_tighter(data, [], [A])
    with pytest.raises(pickup_access.ChangedError, match="重新驗證"):
        _reissue(A, reopening=False)
    assert not _usable_codes(used, A)
    new = _reissue(A, reopening=True)
    used.restart()
    assert _usable_codes(used, A) == {new}


def test_reissue_keeps_the_deadline(used):
    """期限的資料模型已經存在：補發不能變成沒有期限，過期的也不能靠補發恢復。"""
    until = int(time.time()) + 3600
    used.set_session("s1", until)
    code = used.take(name_of(5))
    new = _reissue(name_of(5))
    record = used.record(name_of(5))
    assert used.usable(new) and not used.usable(code)
    assert record["session_id"] == "s1" and pickup_access._data.deadline(pickup_access._data.grants[record["grant_id"]]) == until
    data = pickup_access._data.copy()
    data.change_grant(record["grant_id"], until=1)
    pickup_access._save_tighter(data, [], [name_of(5)])
    with pytest.raises(pickup_access.ChangedError, match="過期"):
        _reissue(name_of(5))
    assert not _usable_codes(used, name_of(5))


def test_unknown_session_never_becomes_unlimited(used):
    """場次紀錄不見、也沒有單筆期限：不知道原本什麼時候到期，不能靠補發或開放變成不限期限。"""
    name = name_of(5)
    used.set_session("s1", int(time.time()) + 3600)
    code = used.take(name)
    data = pickup_access._data.copy()
    data.sessions.pop("s1")
    data.hold(data.current(name)[1], "restored")
    pickup_access._save_tighter(data, [], [name])
    state = used.state()
    with pytest.raises(pickup_access.ChangedError, match="期限"):
        _reissue(name)
    assert pickup_access.photo_state(name)["pickup_token"] is None and pickup_access.status()["openable"] == 0
    assert used.state() == state and not used.usable(code)


def test_replaced_file_is_never_given_a_new_code_before_it_is_confirmed(used):
    seen = _version(A)
    used.overwrite(A, b"another guest")  # 還沒有人發現
    with pytest.raises(pickup_access.ChangedError, match="換掉"):
        pickup_codes.reissue(A, seen, True)
    with pytest.raises(pickup_access.ChangedError, match="換掉"):
        _reissue(A)
    (config.INCOMING_DIR / B).unlink()
    with pytest.raises(pickup_access.ChangedError, match="讀不到"):
        _reissue(B)
    assert not _usable_codes(used, A) and not _usable_codes(used, B)


def test_same_request_again_returns_the_code_that_was_already_issued(used):
    """瀏覽器沒有收到回應而重送：不會再產生一個碼，也不會讓剛交出去的碼失效。"""
    seen = _version(A)
    new = pickup_codes.reissue(A, seen, False)["code"]
    state = used.state()
    assert pickup_codes.reissue(A, seen, False)["code"] == new and used.state() == state
    used.restart()
    assert pickup_codes.reissue(A, seen, False)["code"] == new and _usable_codes(used, A) == {new}
    newer = _reissue(A)  # 重新整理之後再補發：這是新的要求
    assert newer != new and _usable_codes(used, A) == {newer}
    with pytest.raises(pickup_access.ChangedError):  # 更早的要求不能蓋過新的狀態
        pickup_codes.reissue(A, seen, True)
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.revoke({A: seen})
    assert _usable_codes(used, A) == {newer}


def test_request_from_before_someone_else_revoked_is_not_a_repeat(used):
    """甲看到有效的照片 → 乙停用 → 丙補發 → 甲的補發要求才到：不是重送，不能把丙的結果當成甲的。"""
    first = _version(A)
    _revoke(A)
    seen = _version(A)
    new = pickup_codes.reissue(A, seen, True)
    for _ in range(2):
        with pytest.raises(pickup_access.ChangedError):
            pickup_codes.reissue(A, first, True)
        assert pickup_codes.reissue(A, seen, False) == new
        used.restart()


@pytest.mark.parametrize("revoked_first", [False, True])
def test_reissuing_interrupted_at_every_write(used, writes, revoked_first):  # noqa: F811
    if revoked_first:
        _revoke(A)
    start = Snapshot(used)
    writes.start()
    _reissue(A)
    steps = list(writes.log)
    for step in range(1, len(steps) + 1):
        for when in ("before", "after"):
            start.restore()
            writes.start()
            used.restart()
            old = used.codes[A]
            writes.start((step, when))
            with pytest.raises(Crash):
                _reissue(A)
            writes.start()
            used.restart()
            usable = _usable_codes(used, A)
            finished = steps[:step - (when == "before")].count(GUARD) == 1
            if finished:  # 確認紀錄寫入之後才算完成
                assert len(usable) == 1 and old not in usable, (step, when)
            elif (step, when) == (1, "before") and not revoked_first:
                assert usable == {old}
            else:  # 沒有完成：不能留下沒有核准的新碼，也不能恢復原本的
                assert not usable, (step, when)
            status = pickup_access.status()  # 沒有完成時總覽一定看得到：還沒有新的碼，或新的碼還在暫停
            assert status["without_reissue"] + status["interrupted"] + status["held"] == int(not usable and used.record(A)["reason"] != pickup_data.MANUAL), (step, when)
            assert used.usable(used.codes[B])
            state = used.state()
            used.restart()
            assert used.state() == state
            new = _reissue(A)
            assert _usable_codes(used, A) == {new} and new != old
            assert pickup_access.status()["without_reissue"] == 0


@pytest.mark.parametrize("broken", [{GUARD}, {"pickup_access.json"}, {GUARD, "pickup_access.json"}])
def test_reissuing_that_cannot_be_saved_leaves_no_usable_code(used, writes, broken):  # noqa: F811
    writes.broken = broken
    seen = _version(A)
    with pytest.raises(pickup_access.NotSavedError, match="沒有補發"):
        pickup_codes.reissue(A, seen, False)
    assert not _usable_codes(used, A) and not used.usable(used.codes[A]) and pickup_access.status()["without_reissue"] == 1
    writes.broken = set()
    pickup_access.retry_save()
    used.restart()
    assert not _usable_codes(used, A)
    new = _reissue(A)
    used.restart()
    assert _usable_codes(used, A) == {new}


def test_nothing_is_reissued_while_an_earlier_revocation_is_not_saved(used, writes):  # noqa: F811
    writes.broken = {GUARD}
    _revoke(B)
    with pytest.raises(pickup_access.NotSavedError, match="先前停用"):
        _reissue(A)
    assert _usable_codes(used, A) == {used.codes[A]}


# ── 並行 ───────────────────────────────────────────────────

def test_revoking_reissuing_and_deleting_the_same_photo_at_once(used):
    """每一輪都從同一個畫面送出；不論誰先到，最多只有一個有效的取件碼，舊碼一定失效。"""
    for index in range(10, 40):
        name = name_of(index)
        old, seen = used.take(name), None
        seen = _version(name)
        barrier = threading.Barrier(4)

        def run(action):
            barrier.wait()
            try:
                return action()
            except pickup_access.ChangedError:
                return None

        def delete():
            (config.INCOMING_DIR / name).unlink()
            pickup_codes.forget_codes([name])

        with ThreadPoolExecutor(4) as pool:
            jobs = [lambda: pickup_access.revoke({name: seen}), lambda: pickup_codes.reissue(name, seen, False)["code"],
                    lambda: pickup_codes.reissue(name, seen, False)["code"], *([delete] if index % 2 else [lambda: None])]
            results = [job.result(30) for job in [pool.submit(run, action) for action in jobs]]
        assert not used.usable(old)
        issued = {code for code in results[1:3] if code}
        assert len(issued) <= 1
        if index % 2:
            assert name not in pickup_access._data.by_file and not any(used.usable(code) for code in issued)
        else:
            assert _usable_codes(used, name) <= issued
    state = used.state()
    used.restart()
    assert used.state() == state


# ── 還原、清空與重置 ─────────────────────────────────────────

@pytest.fixture
def archived(used):
    used.archive = used.root / "b.zip"
    backup.create_backup(used.archive, config.STORAGE_DIR)
    return used


def _restore(shop):  # noqa: F811
    backup.restore_backup(shop.archive, config.STORAGE_DIR)
    shop.restart()


def test_older_backup_does_not_bring_back_what_was_revoked_or_reissued(archived):
    _revoke(A)
    new = _reissue(B)
    _restore(archived)
    assert not any(archived.usable(archived.codes[name]) for name in (A, B)) and archived.usable(archived.codes[C])
    assert _usable_codes(archived, B) == {new}  # 同一台主機以目前的狀態為準
    assert archived.record(A)["state"] == "revoked"
    if pickup_access.status()["openable"]:
        open_shown()
    archived.restart()
    assert not any(archived.usable(archived.codes[name]) for name in (A, B))


def test_revoked_then_deleted_photo_stays_revoked_after_a_restore(archived):
    _revoke(A)
    new = _reissue(B)
    for name in (A, B):
        (config.INCOMING_DIR / name).unlink()
    pickup_codes.forget_codes([A, B])
    _restore(archived)
    if pickup_access.status()["openable"]:
        open_shown()
    assert not any(archived.usable(code) for code in (archived.codes[A], archived.codes[B]))
    assert pickup_access.code_used(new)


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("gone", ["deleted", "cleared"])
def test_unrecorded_revocation_survives_deleting_restart_and_restore(archived, writes, monkeypatch, gone, full):  # noqa: F811
    """歷史紀錄寫不進去或已滿 → 停用、補發 → 刪除或清空 → 重新啟動 → 還原 → 全部開放：停用的碼仍然不能用。"""
    with monkeypatch.context() as patched:
        if full:
            patched.setattr(config, "PICKUP_LEDGER_MAX_BYTES", pickup_access._ledger.size + 40)
        else:
            writes.broken = {LEDGER}
        _revoke(A)
        _reissue(B)
        if gone == "cleared" and not full:  # 清空時一定要寫得進歷史紀錄，否則整個拒絕
            with pytest.raises(OSError):
                pickup_access.clear()
            writes.broken = set()
        for name in (A, B, C):
            (config.INCOMING_DIR / name).unlink()
        pickup_access.clear() if gone == "cleared" else pickup_codes.forget_codes([A, B, C])
        archived.restart()
        archived.restart()
        assert all(pickup_access.code_used(archived.codes[name]) for name in (A, B))
        _restore(archived)
        open_shown()
        archived.restart()
        assert not any(archived.usable(archived.codes[name]) for name in (A, B)) and archived.usable(archived.codes[C])


def test_restore_is_refused_while_the_current_records_cannot_be_read(archived, monkeypatch):
    """停用的證據可能只在目前的授權檔：讀不到時不還原，資料不變；恢復正常後再還原，停用的碼仍然不能用。"""
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", pickup_access._ledger.size + 40)
    _revoke(A)
    state = config.PICKUP_ACCESS_FILE.read_bytes()

    def fail(*_args):
        raise OSError(5, "Input/output error")

    for name in ("read_guard", "read_ledger"):
        with monkeypatch.context() as patched:
            patched.setattr(pickup_access.pickup_records, name, fail)
            with pytest.raises(OSError, match="沒有還原"):
                backup.restore_backup(archived.archive, config.STORAGE_DIR)
        assert config.PICKUP_ACCESS_FILE.read_bytes() == state
    _restore(archived)
    if pickup_access.status()["openable"]:
        open_shown()
    archived.restart()
    assert not archived.usable(archived.codes[A]) and archived.usable(archived.codes[B])


@pytest.mark.parametrize("gone", ["deleted", "cleared", "restored"])
def test_revocation_learned_from_a_backup_is_remembered_after_the_photo_is_gone(archived, gone):
    """新主機由備份得知已停用（沒有原本的碼）→ 照片刪除、清空或被另一份備份取代 → 還原更早的備份：不能重新開放。"""
    older, newer, empty = archived.archive, archived.root / "newer.zip", archived.root / "empty.zip"
    _revoke(A)
    new = _reissue(B)
    backup.create_backup(newer, config.STORAGE_DIR)
    for name in (A, B, C):
        (config.INCOMING_DIR / name).unlink()
    pickup_codes.forget_codes([A, B, C])
    archived.take(name_of(9))
    backup.create_backup(empty, config.STORAGE_DIR)
    for name in ("storage", "private"):
        shutil.rmtree(archived.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    archived.archive = newer
    _restore(archived)
    if gone == "restored":
        archived.archive = empty
        _restore(archived)
    else:
        for name in (A, B, C):
            (config.INCOMING_DIR / name).unlink()
        pickup_access.clear() if gone == "cleared" else pickup_codes.forget_codes([A, B, C])
    archived.restart()
    archived.archive = older
    _restore(archived)
    open_shown()
    archived.restart()
    assert not any(archived.usable(code) for code in (archived.codes[A], archived.codes[B], new)) and archived.usable(archived.codes[C])
    assert archived.record(A)["state"] == archived.record(B)["state"] == "revoked"


@pytest.mark.parametrize("fresh", [False, True])
def test_restoring_keeps_an_unknown_deadline_unknown(used, fresh):
    """備份裡的場次紀錄不見、也沒有期限：還原後仍然不能補發或開放，不會變成不限期限。"""
    name = name_of(5)
    used.set_session("s1", int(time.time()) + 3600)
    code = used.take(name)
    data = pickup_access._data.copy()
    data.sessions.pop("s1")
    pickup_access._save_tighter(data, [], [name])
    used.archive = used.root / "b.zip"
    backup.create_backup(used.archive, config.STORAGE_DIR)
    if fresh:
        for folder in ("storage", "private"):
            shutil.rmtree(used.root / folder)
        config.INCOMING_DIR.mkdir(parents=True)
    else:
        (config.INCOMING_DIR / name).write_bytes(b"different content")  # 不能證明是同一張
    for _ in range(2):
        _restore(used)
        if pickup_access.status()["openable"]:
            open_shown()
        with pytest.raises(pickup_access.ChangedError, match="期限"):
            _reissue(name)
        assert not used.usable(code) and pickup_access.photo_state(name)["pickup_token"] is None


def test_code_deleted_and_opened_again_while_the_history_cannot_be_written(archived, writes):  # noqa: F811
    writes.broken = {LEDGER}
    (config.INCOMING_DIR / C).unlink()
    pickup_codes.forget_codes([C])
    _restore(archived)
    open_shown()
    writes.broken = set()
    for _ in range(3):  # 補記之後也不能把已經開放的當成已刪除
        archived.restart()
        assert archived.usable(archived.codes[C])


@pytest.mark.parametrize("reissued_here", [False, True])
@pytest.mark.parametrize("opened", [0, 1, 3])
def test_revocation_in_a_backup_wins_whatever_the_version(archived, opened, reissued_here):
    """主機 A 停用之後的備份，還原到已經用較早備份開放過的主機 B：版本比較大也不能讓停用的碼繼續有效。"""
    older, newer = archived.archive, archived.root / "newer.zip"
    _revoke(A)
    backup.create_backup(newer, config.STORAGE_DIR)
    for name in ("storage", "private"):
        shutil.rmtree(archived.root / name)
    config.INCOMING_DIR.mkdir(parents=True)
    _restore(archived)
    open_shown()
    for _ in range(opened):
        data = pickup_access._data.copy()
        data.hold(data.current(A)[1], "restored")
        pickup_access._save_tighter(data, [], [A])
        open_shown()
    assert older.exists() and archived.usable(archived.codes[A])
    new = _reissue(A) if reissued_here else None
    archived.archive = newer
    for _ in range(2):
        _restore(archived)
        if pickup_access.status()["openable"]:
            open_shown()
        archived.restart()
        assert not archived.usable(archived.codes[A]) and pickup_access.code_used(archived.codes[A])
        assert _usable_codes(archived, A) == ({new} if new else set())  # 這台主機另外補發的不受影響
        assert archived.usable(archived.codes[B])


@pytest.mark.parametrize("cleared", [False, True])
def test_backup_with_revoked_and_reissued_photos_on_another_host(used, cleared):
    """另一台主機（或整個清空的主機）只有備份可以依據：備份裡已經停用的不能開放，其餘等 admin 確認。"""
    _revoke(A)
    new = _reissue(B)
    used.archive = used.root / "b.zip"
    backup.create_backup(used.archive, config.STORAGE_DIR)
    if cleared:
        for name in (A, B, C):
            (config.INCOMING_DIR / name).unlink()
        pickup_codes.forget_codes([A, B, C])
    else:
        for name in ("storage", "private"):
            shutil.rmtree(used.root / name)
        config.INCOMING_DIR.mkdir(parents=True)
    _restore(used)
    assert not any(used.usable(code) for code in (*used.codes.values(), new))
    open_shown()
    used.restart()
    assert used.usable(used.codes[C]) and _usable_codes(used, B) == {new}
    assert not used.usable(used.codes[A]) and not used.usable(used.codes[B])
    # 另一台主機沒有指紋，不知道以前的碼：改發較長的碼，不會和以前的重複
    assert all(pickup_access.code_used(used.codes[name]) for name in (A, B)) or len(used.take(name_of(9))) == 8


def test_losing_the_history_keeps_revoked_photos_revoked(used):
    _revoke(A)
    new = _reissue(B)
    (used.private / LEDGER).unlink()
    used.restart()
    assert not used.usable(used.codes[A]) and not used.usable(used.codes[B]) and _usable_codes(used, B) == {new}
    assert not pickup_access.history_complete() and len(used.take(name_of(9))) == 8


def test_losing_the_records_keeps_revoked_codes_ended(used):
    """授權檔遺失，連 photo_codes.json 都換成停用之前的：由歷史紀錄的指紋認出已經停用的碼。"""
    _revoke(A)
    _reissue(B)
    config.PICKUP_ACCESS_FILE.unlink()
    config.PHOTO_CODES_FILE.write_text(json.dumps(used.codes), encoding="utf-8")
    used.restart()
    assert open_shown() == 1  # 只有 C
    assert not used.usable(used.codes[A]) and not used.usable(used.codes[B]) and used.usable(used.codes[C])


# ── 停用的紀錄只剩一份、或分散在不同備份時 ─────────────────────

def _fresh_host(shop):  # noqa: F811
    for name in ("storage", "private"):
        shutil.rmtree(shop.root / name)
    config.INCOMING_DIR.mkdir(parents=True)


def _open_all():
    if pickup_access.status()["openable"]:
        open_shown()


@pytest.mark.parametrize("lost", ["damaged", "missing"])
def test_waiting_records_survive_losing_the_history(archived, monkeypatch, lost):
    """歷史紀錄已滿 → 停用並刪除 → 歷史紀錄又損壞或不見：授權檔裡待補記的停用仍然認得出來。"""
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", pickup_access._ledger.size + 40)
    _revoke(A)
    (config.INCOMING_DIR / A).unlink()
    pickup_codes.forget_codes([A])
    path = archived.private / LEDGER
    path.write_bytes(path.read_bytes()[:40]) if lost == "damaged" else path.unlink()
    archived.restart()
    assert not pickup_access.history_complete() and pickup_access.code_used(archived.codes[A])
    _restore(archived)
    _open_all()
    archived.restart()
    assert not archived.usable(archived.codes[A]) and archived.usable(archived.codes[B])


def test_waiting_records_of_another_history_pause_pickup(archived, writes):  # noqa: F811
    """受保護資料夾換成另一份：認不出待補記的指紋，不能當成已經補記。"""
    writes.broken = {LEDGER}
    _revoke(A)
    writes.broken = set()
    state = config.PICKUP_ACCESS_FILE.read_bytes()
    pickup_records.write_ledger(pickup_records.Ledger.new(complete=True))
    archived.restart()
    assert pickup_access.status()["problem"]
    with pytest.raises(pickup_access.UnavailableError):
        pickup_access.locate(archived.codes[B])
    with pytest.raises(OSError):
        backup.restore_backup(archived.archive, config.STORAGE_DIR)
    assert config.PICKUP_ACCESS_FILE.read_bytes() == state


def test_first_restore_remembers_revoked_photos_that_are_not_in_the_backup(archived):
    """全新主機先還原「已停用、照片檔案不在」的備份，再還原更早的備份：已經知道停用，就不能重新開放。"""
    older, newer = archived.archive, archived.root / "newer.zip"
    _revoke(A)
    (config.INCOMING_DIR / A).unlink()
    backup.create_backup(newer, config.STORAGE_DIR)
    _fresh_host(archived)
    archived.archive = newer
    _restore(archived)
    archived.archive = older
    _restore(archived)
    _open_all()
    archived.restart()
    assert not archived.usable(archived.codes[A]) and archived.usable(archived.codes[B])


def test_waiting_records_inside_a_backup_are_used_on_a_new_host(archived, monkeypatch):
    older, newer = archived.archive, archived.root / "newer.zip"
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", pickup_access._ledger.size + 40)
    _revoke(A)
    (config.INCOMING_DIR / A).unlink()
    pickup_codes.forget_codes([A])
    backup.create_backup(newer, config.STORAGE_DIR)
    _fresh_host(archived)
    archived.archive = newer
    _restore(archived)
    assert pickup_access.code_used(archived.codes[A])
    archived.archive = older
    _restore(archived)
    _open_all()
    archived.restart()
    assert not archived.usable(archived.codes[A]) and archived.usable(archived.codes[B])


def test_code_learned_after_the_revocation_is_remembered(archived):
    """先從備份得知已停用（沒有原本的碼），之後才從更早的備份看到那個碼：也要記下來，只有舊格式的備份不能再開放它。"""
    older, newer = archived.archive, archived.root / "newer.zip"
    _revoke(A)
    backup.create_backup(newer, config.STORAGE_DIR)
    _fresh_host(archived)
    archived.archive = newer
    _restore(archived)
    archived.archive = older
    _restore(archived)
    for _ in range(2):
        assert pickup_access.code_used(archived.codes[A])
        archived.restart()
    (config.INCOMING_DIR / A).unlink()
    pickup_codes.forget_codes([A])
    legacy = archived.root / "legacy.zip"
    with zipfile.ZipFile(older) as source, zipfile.ZipFile(legacy, "w") as target:
        for item in source.infolist():
            content, name = source.read(item), config.PICKUP_ACCESS_FILE.name
            if item.filename.endswith("manifest.json"):
                manifest = json.loads(content)
                manifest["files"].pop(name)
                content = json.dumps(manifest).encode()
            if item.filename != name:
                target.writestr(item, content)
    archived.archive = legacy
    _restore(archived)
    _open_all()
    archived.restart()
    assert not archived.usable(archived.codes[A])


def test_startup_reads_the_waiting_records_too(archived, writes):  # noqa: F811
    """歷史紀錄和 photo_codes.json 都寫不進去 → 刪除 → 同名檔案又出現 → 重新啟動：舊碼不能跟著回來。"""
    content = (config.INCOMING_DIR / A).read_bytes()
    _revoke(A)
    ended = _reissue(A)
    writes.broken = {LEDGER, config.PHOTO_CODES_FILE.name}
    (config.INCOMING_DIR / A).unlink()
    pickup_codes.forget_codes([A])
    (config.INCOMING_DIR / A).write_bytes(content)
    writes.broken = {LEDGER}
    archived.restart()
    _open_all()
    writes.broken = set()
    for _ in range(2):
        archived.restart()
        assert not archived.usable(ended) and not archived.usable(archived.codes[A]) and archived.usable(archived.codes[B])


# ── 停用前的檔案核對、重送與無法確認的結果 ─────────────────────

@pytest.mark.parametrize("error", [PermissionError(13, "Permission denied"), OSError(5, "Input/output error")])
def test_photo_that_cannot_be_read_stops_the_whole_batch(used, monkeypatch, error):
    targets, real = {name: _version(name) for name in (A, B)}, pickup_access._stat

    def fail(path):
        if Path(path).name == B:
            raise error
        return real(path)

    with monkeypatch.context() as patched:
        patched.setattr(pickup_access, "_stat", fail)
        with pytest.raises(pickup_access.ChangedError, match="讀不到"):
            pickup_access.revoke(targets)
    assert used.usable(used.codes[A]) and used.record(B)["state"] == "active"
    (config.INCOMING_DIR / B).unlink()  # 確定已經不在的照樣可以停用
    assert pickup_access.revoke(targets).revoked == 2


def test_photo_deleted_between_the_checks_is_a_change_not_a_crash(used, monkeypatch):
    targets, real = {A: _version(A), B: _version(B)}, pickup_access.check_revoke

    def then_deleted(asked):
        result = real(asked)
        monkeypatch.setattr(pickup_access, "check_revoke", real)
        (config.INCOMING_DIR / A).unlink()
        pickup_codes.forget_codes([A])
        return result

    monkeypatch.setattr(pickup_access, "check_revoke", then_deleted)
    with pytest.raises(pickup_access.ChangedError):
        pickup_access.revoke(targets)
    assert used.usable(used.codes[B])


@pytest.mark.parametrize("then", ["replaced", "missing", "touched"])
def test_repeated_reissue_is_checked_against_the_file(used, then):
    seen = _version(A)
    done = pickup_codes.reissue(A, seen, False)
    assert pickup_codes.reissued(A, seen) == done
    if then == "missing":
        (config.INCOMING_DIR / A).unlink()
    else:
        used.overwrite(A, b"another photo" if then == "replaced" else (config.INCOMING_DIR / A).read_bytes())
    if then == "touched":  # 內容相同：核對之後照樣回傳
        assert pickup_codes.reissued(A, seen)["code"] == done["code"]
    else:
        with pytest.raises(pickup_access.ChangedError):
            pickup_codes.reissued(A, seen)


@pytest.mark.parametrize("put_back", [True, False])
def test_unconfirmed_guard_write_is_undone_or_reported(used, writes, monkeypatch, put_back):  # noqa: F811
    """確認紀錄已經換成新的檔案、同步卻失敗，授權檔也寫不回去：改回原本的次數；連這也做不到就明說結果無法確認。"""
    real, failed = private_dir.replace_file, []

    def replaced_then_failed(name, content, label):
        if name == GUARD and not failed:
            real(name, content, label)
            failed.append(name)
            writes.broken = {"pickup_access.json"} | (set() if put_back else {GUARD})
            raise private_dir.PrivateDirError("同步失敗")
        real(name, content, label)

    seen = _version(A)
    with monkeypatch.context() as patched:
        patched.setattr(private_dir, "replace_file", replaced_then_failed)
        with pytest.raises(pickup_access.NotSavedError, match="沒有補發" if put_back else "無法確認補發的結果"):
            pickup_codes.reissue(A, seen, False)
    assert not _usable_codes(used, A)
    writes.broken = set()
    used.restart()
    assert not used.usable(used.codes[A])
    assert len(_usable_codes(used, A)) == (0 if put_back else 1)
    new = _reissue(A)
    used.restart()
    assert _usable_codes(used, A) == {new}


# ── API：權限與再次驗證 ─────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_earlier_revocations():
    pickup_revocation._recent.clear()
    photo_deletion._recent.clear()
    yield
    pickup_revocation._recent.clear()
    photo_deletion._recent.clear()


def _send(client, path, name=None, proof=None, version=None, **body):
    if name:
        body |= {"filename": name, "version": version or _version(name)}
    return post(client, f"{PICKUP}/{path}", **body, **(proof or {}))


def _proof(client):
    return {"password": ADMIN, "code": fresh_totp("admin", client.secret)}


def _targets(*names):
    return [{"filename": name, "version": _version(name)} for name in names]


def test_every_role_can_do_exactly_what_was_approved(desk, staff):  # noqa: F811
    active, held, revoked = (desk.names[state] for state in ("active", "held", "revoked"))
    nobody = TestClient(main.app)
    for path, body in (("revoke", {"name": active}), ("reissue", {"name": active}), ("revoke-selected", {"photos": _targets(active)})):
        assert _send(nobody, path, **body).status_code == 401
    staff_proof = {"password": STAFF, "code": fresh_totp("staff", staff.secret)}
    for name in (active, held, revoked):
        assert _send(staff, "reissue", name, staff_proof).status_code == 403
    assert _send(staff, "revoke-selected", photos=_targets(active), proof=staff_proof).status_code == 403
    assert post(staff, f"{PICKUP}/open", token="x", **staff_proof).status_code == 403
    assert desk.usable(desk.codes["active"]) and staff.get(f"{PICKUP}/status").status_code == 200
    assert _send(staff, "revoke", active).json()["revoked"] == 1  # 子帳號可以，不必再次驗證
    assert _send(desk.admin, "revoke", held).json()["revoked"] == 1
    assert not desk.usable(desk.codes["active"])


def test_batch_needs_password_and_a_new_code_every_time(desk):
    names = [desk.names[state] for state in ("active", "held", "revoked")]
    grant(desk.admin.cookies["pb_session"], step_up.REISSUE, step_up.ACCOUNTS, step_up.CONNECTIONS)
    assert _send(desk.admin, "revoke-selected", photos=_targets(*names)).status_code == 422
    assert _send(desk.admin, "revoke-selected", photos=_targets(*names), password=ADMIN).status_code == 403
    assert desk.usable(desk.codes["active"])
    proof = _proof(desk.admin)
    done = _send(desk.admin, "revoke-selected", photos=_targets(*names), proof=proof)
    done = done.json()  # 原本就已停用的那一張仍然公開：不能說全部都隱藏了
    assert (done["revoked"], done["already"], done["gallery_hidden"]) == (2, 1, False) and "先前已經停用" in done["gallery_error"]
    assert site_settings.load_gallery_hidden() == set(names[:2])
    assert _send(desk.admin, "revoke-selected", photos=_targets(*names), proof=proof).json()["reason"] == "used_code"
    many = [{"filename": f"{index}.jpg", "version": "x"} for index in range(config.PICKUP_REVOKE_MAX + 1)]
    twice = [{"filename": names[0], "version": "old"}, *_targets(names[0])]
    assert _send(desk.admin, "revoke-selected", photos=twice, proof=_proof(desk.admin)).status_code == 400
    for photos in ([], many):
        assert _send(desk.admin, "revoke-selected", photos=photos, proof=_proof(desk.admin)).status_code == 422


def test_batch_that_no_longer_matches_revokes_nothing(desk):
    photos = _targets(desk.names["active"], desk.names["held"])
    pickup_access.open_held([desk.names["held"]], pickup_access.photo_state(desk.names["held"])["pickup_token"])
    assert _send(desk.admin, "revoke-selected", photos=photos, proof=_proof(desk.admin)).status_code == 409
    assert desk.usable(desk.codes["active"]) and desk.usable(desk.codes["held"])


def test_reissue_uses_only_its_own_verification(desk, monkeypatch):
    """目前可以取件的：10 分鐘內驗證過補發這一類就可以；帳號或連線的驗證不算，補發的也不能拿去做別的。"""
    client, name = desk.admin, desk.names["active"]
    token = client.cookies["pb_session"]
    grant(token, step_up.ACCOUNTS, step_up.CONNECTIONS)
    refused = _send(client, "reissue", name)
    assert (refused.status_code, refused.json()["reason"], refused.json()["scope"]) == (403, "step_up_required", "reissue")
    mfa_tickets.clear()
    assert post(client, "/api/admin/step-up", scope="reissue", **_proof(client)).status_code == 200
    for path, body in (("/api/admin/accounts", {"username": "new", "password": "new-password-1"}), ("/api/admin/cloudflare/start", {})):
        assert post(client, path, **body).json()["reason"] == "step_up_required"
    first = _send(client, "reissue", name).json()
    second = _send(client, "reissue", name).json()
    assert first["code"] != second["code"] and _usable_codes(desk, name) == {second["code"]}
    assert second["pickup"] == "active"
    now = time.monotonic() + config.STEP_UP_SECONDS + 1
    monkeypatch.setattr(mfa_tickets, "time", SimpleNamespace(monotonic=lambda: now))
    assert _send(client, "reissue", name).json()["reason"] == "step_up_required"


@pytest.mark.parametrize("state", ["held", "revoked"])
def test_reopening_by_reissue_is_verified_every_time(desk, state):
    client, name = desk.admin, desk.names[state]
    grant(client.cookies["pb_session"], step_up.REISSUE)
    assert _send(client, "reissue", name).status_code in (400, 403)
    assert not _usable_codes(desk, name)
    done = _send(client, "reissue", name, _proof(client))
    assert done.status_code == 200 and _usable_codes(desk, name) == {done.json()["code"]}


@pytest.mark.parametrize("state", ["active", "held", "revoked"])
def test_reissue_sent_again_returns_the_same_result_without_a_new_verification(desk, state):
    """沒有收到回應而重送：回傳已經發出的結果，不改變資料，也不要求再驗證一次。只有 admin 可以。"""
    client, name = desk.admin, desk.names[state]
    version, proof = _version(name), _proof(client)
    if state == "active":
        grant(client.cookies["pb_session"], step_up.REISSUE)
    first = _send(client, "reissue", name, proof, version)
    mfa_tickets.clear()
    records = desk.state()
    again = _send(client, "reissue", name, proof, version)
    assert first.status_code == again.status_code == 200 and again.json() == first.json() and desk.state() == records
    assert _send(TestClient(main.app), "reissue", name, proof, version).status_code == 401
    pickup_access.revoke({name: _version(name)})  # 之後停用了：不能再回傳那個碼
    late = _send(client, "reissue", name, proof, version)
    assert late.status_code == 409 and first.json()["code"] not in late.text


@pytest.mark.parametrize("then", ["revoke", "reissue"])
def test_result_changed_before_the_answer_is_not_handed_out(desk, monkeypatch, then):
    """補發完成後、回覆之前，另一個人又停用或補發：不能回覆已經失效的碼，也不能混合兩個時間點的狀態。"""
    client, name = desk.admin, desk.names["active"]
    grant(client.cookies["pb_session"], step_up.REISSUE)
    issued = []

    async def broadcast(_message):
        issued.append(pickup_access.photo_state(name)["code"])
        _revoke(name) if then == "revoke" else _reissue(name)

    monkeypatch.setattr(realtime.manager, "broadcast", broadcast)
    answer = _send(client, "reissue", name)
    assert answer.status_code == 409 and issued[0] not in answer.text and not desk.usable(issued[0])
    text = client.get("/api/admin/audit-log").json()
    entry = next(item for item in text["entries"] if item["action"] == "補發取件碼")  # 已經執行：要留下紀錄
    assert entry["status"] == 409 and entry["detail"]["superseded"] is True and issued[0] not in json.dumps(text)
    before = len(text["entries"])
    assert _send(client, "reissue", name, _proof(client), version="0" * 32).status_code == 409  # 沒有執行的照舊不記錄
    assert len(client.get("/api/admin/audit-log").json()["entries"]) == before


@pytest.mark.parametrize("state, text", [("expired", "過期"), ("changed", "換掉")])
def test_expired_or_replaced_photo_is_not_reissued(desk, state, text):
    refused = _send(desk.admin, "reissue", desk.names[state], _proof(desk.admin))
    assert refused.status_code == 409 and text in refused.json()["detail"]


def test_photo_revoked_while_the_reissue_was_on_its_way_stays_revoked(desk, monkeypatch):
    client, name = desk.admin, desk.names["active"]
    grant(client.cookies["pb_session"], step_up.REISSUE)
    version = _version(name)
    token = client.get("/api/auth/csrf").json()["token"]
    gate = Gate(monkeypatch, pickup_codes, "reissue")
    answer = interrupt(gate, lambda: client.post(f"{PICKUP}/reissue", json={"filename": name, "version": version}, headers={"X-CSRF-Token": token}),
                       lambda: pickup_access.revoke({name: version}))
    assert answer.status_code == 409 and not _usable_codes(desk, name)


def test_signing_out_before_the_commit_stops_it(desk, monkeypatch):
    client, name = desk.admin, desk.names["active"]
    photos, proof = _targets(name), _proof(client)
    token = client.get("/api/auth/csrf").json()["token"]
    real = pickup_access.check_revoke

    def check(targets):
        auth._sessions.clear()
        return real(targets)

    monkeypatch.setattr(pickup_access, "check_revoke", check)
    response = client.post(f"{PICKUP}/revoke-selected", json={"photos": photos, **proof}, headers={"X-CSRF-Token": token})
    assert response.status_code in (401, 403) and desk.usable(desk.codes["active"])


# ── 子帳號 10 分鐘 50 張 ─────────────────────────────────────

@pytest.fixture
def many(desk):
    desk.many = [name_of(index) for index in range(100, 100 + config.STAFF_REVOKE_LIMIT + 5)]
    for name in desk.many:
        desk.take(name)
    return desk


def test_staff_can_revoke_fifty_within_ten_minutes(many, staff, monkeypatch):  # noqa: F811
    limit = config.STAFF_REVOKE_LIMIT
    assert limit == 50 and config.STAFF_REVOKE_WINDOW_SECONDS == 600
    for name in many.many[:limit]:
        assert _send(staff, "revoke", name).status_code == 200
    assert _send(staff, "revoke", many.many[0]).json()["already"] == 1  # 重複執行不計次
    again = _sign_in("staff", STAFF, staff.secret)  # 重新登入仍然是同一個帳號
    for client in (staff, again):
        refused = _send(client, "revoke", many.many[limit])
        assert refused.status_code == 403 and "50" in refused.json()["detail"]
    assert pickup_access.photo_state(many.many[limit])["pickup"] == "active"
    assert not photo_deletion._recent  # 和刪除次數分開
    assert _send(many.admin, "revoke", many.many[limit]).status_code == 200  # admin 不受限制
    later = time.monotonic() + config.STAFF_REVOKE_WINDOW_SECONDS + 1
    monkeypatch.setattr(pickup_revocation, "time", SimpleNamespace(monotonic=lambda: later))
    assert _send(staff, "revoke", many.many[limit + 1]).status_code == 200


def test_deleting_does_not_use_up_the_revocations(many, staff):  # noqa: F811
    identity = auth.session_identity(staff.cookies["pb_session"])
    photo_deletion._recent[identity.user_id] = [photo_deletion._Entry(time.monotonic(), config.STAFF_DELETE_LIMIT)]
    assert _send(staff, "revoke", many.many[0]).status_code == 200


def test_requests_at_the_same_moment_never_exceed_the_limit(many, staff):  # noqa: F811
    identity = auth.session_identity(staff.cookies["pb_session"])
    pickup_revocation._recent[identity.user_id] = [pickup_revocation.Entry(time.monotonic(), config.STAFF_REVOKE_LIMIT - 3)]
    names, barrier = many.many[:12], threading.Barrier(12)

    def one(_name):
        barrier.wait()
        try:
            return pickup_revocation.reserve(identity, 1)
        except pickup_revocation.RevocationRefused:
            return None

    with ThreadPoolExecutor(12) as pool:
        assert sum(entry is not None for entry in pool.map(one, names)) == 3


def test_refused_or_changed_revocation_gives_the_quota_back(many, staff, monkeypatch):  # noqa: F811
    def changed(_targets):
        raise pickup_access.ChangedError("x")

    with monkeypatch.context() as patched:
        patched.setattr(pickup_access, "revoke", changed)
        assert _send(staff, "revoke", many.many[0]).status_code == 409
    assert sum(entry.count for entries in pickup_revocation._recent.values() for entry in entries) == 0


# ── 結果、公開入口與相簿 ─────────────────────────────────────

def test_unsaved_revocation_is_an_error_not_a_success(desk, monkeypatch):
    def fail(_data):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(pickup_access, "_write_access", fail)
        answer = _send(desk.admin, "revoke", desk.names["active"])
        assert answer.status_code == 500 and "無法保存" in answer.json()["detail"]
        assert not desk.usable(desk.codes["active"]) and desk.admin.get(f"{PICKUP}/status").json()["unsaved"]
        assert desk.names["active"] in site_settings.load_gallery_hidden()
    assert _send(desk.admin, "revoke", desk.names["active"]).status_code == 200
    assert not desk.admin.get(f"{PICKUP}/status").json()["unsaved"]


def _last_audit(client, *codes):
    """最後一筆操作紀錄的 (狀態碼, 結果)，並確認紀錄裡沒有取件碼。"""
    text = client.get("/api/admin/audit-log").text
    assert not [code for code in codes if code and code in text]
    entry = json.loads(text)["entries"][0]
    return entry["status"], entry["detail"].get("outcome")


@pytest.mark.parametrize("broken, status, outcome", [
    ((), 200, "completed"), (("pickup_access.json",), 500, "failed"), ((GUARD,), 500, "failed"), (("sync",), 500, "failed"),
    (("sync", "pickup_access.json"), 500, "failed"), (("sync", "pickup_access.json", GUARD), 500, "unconfirmed"),
])
def test_every_reissue_result_is_told_apart(desk, writes, monkeypatch, broken, status, outcome):  # noqa: F811
    """正常、授權檔或確認紀錄寫不進去、已替換但同步失敗、寫回也失敗：任何時候最多一個有效的碼，重送與重新啟動不會多發。"""
    client, name = desk.admin, desk.names["active"]
    grant(client.cookies["pb_session"], step_up.REISSUE)
    seen, old, real, failed = _version(name), desk.codes["active"], private_dir.replace_file, []

    def replaced_then_failed(file, content, label):
        real(file, content, label)
        if file == GUARD and "sync" in broken and not failed:
            failed.append(file)
            writes.broken = set(broken) - {"sync"}
            raise private_dir.PrivateDirError("同步失敗")

    if "sync" not in broken:
        writes.broken = set(broken)
    with monkeypatch.context() as patched:
        patched.setattr(private_dir, "replace_file", replaced_then_failed)
        answer = _send(client, "reissue", name, version=seen)
        assert answer.status_code == status and len(_usable_codes(desk, name)) == (status == 200) and not desk.usable(old)
        assert _last_audit(client, old, answer.json().get("code")) == (status, outcome)
        shown = client.get(f"{PICKUP}/status").json()
        assert shown["unconfirmed"] is (outcome == "unconfirmed")
        again = _send(client, "reissue", name, version=seen)  # 沒有收到回應或失敗後，原本的要求再送一次
    if status == 200:
        assert again.json() == answer.json()
    else:
        assert again.status_code == 409 and not _usable_codes(desk, name)
        assert "重新啟動" in answer.json()["detail"] or outcome != "unconfirmed"
        writes.broken = set()
        assert pickup_access.retry_save() and not client.get(f"{PICKUP}/status").json()["unconfirmed"]
    usable = _usable_codes(desk, name)
    desk.restart()
    assert _usable_codes(desk, name) == usable and not desk.usable(old)
    new = _send(client, "reissue", name, _proof(client)).json()["code"]
    desk.restart()
    assert _usable_codes(desk, name) == {new}


def test_unconfirmed_reissue_is_settled_by_a_restart_too(desk, writes, monkeypatch):  # noqa: F811
    """結果不明時服務就重新啟動：以磁碟為準，卡片看得到唯一有效的碼；原本的要求重送只會取得同一個碼。"""
    client, name = desk.admin, desk.names["active"]
    grant(client.cookies["pb_session"], step_up.REISSUE)
    seen, real, failed = _version(name), private_dir.replace_file, []

    def replaced_then_failed(file, content, label):
        real(file, content, label)
        if file == GUARD and not failed:
            failed.append(file)
            writes.broken = {GUARD, "pickup_access.json"}
            raise private_dir.PrivateDirError("同步失敗")

    with monkeypatch.context() as patched:
        patched.setattr(private_dir, "replace_file", replaced_then_failed)
        assert _send(client, "reissue", name, version=seen).status_code == 500
    writes.broken = set()
    desk.restart()
    code = pickup_access.photo_state(name)["code"]
    assert _usable_codes(desk, name) == {code} and not desk.usable(desk.codes["active"])
    assert not client.get(f"{PICKUP}/status").json()["unconfirmed"]
    assert _send(client, "reissue", name, version=seen).json()["code"] == code and _usable_codes(desk, name) == {code}


def test_unconfirmed_notice_does_not_outlive_a_reset(used, writes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pickup_access, "_unsaved", True)
    monkeypatch.setattr(pickup_access, "_unconfirmed", True)
    assert pickup_access.status()["unconfirmed"]
    pickup_access.clear()
    monkeypatch.setattr(pickup_access, "_unsaved", True)  # 之後另一筆單純沒有保存的停用
    assert pickup_access.status()["unsaved"] and not pickup_access.status()["unconfirmed"]


@pytest.mark.parametrize("put_back", [True, False])
def test_unconfirmed_opening_is_undone_or_reported(used, writes, monkeypatch, put_back):  # noqa: F811
    data = pickup_access._data.copy()
    data.hold(data.current(A)[1], "restored")
    pickup_access._save_tighter(data, [], [A])
    real, failed = private_dir.replace_file, []

    def replaced_then_failed(file, content, label):
        real(file, content, label)
        if file == GUARD and not failed:
            failed.append(file)
            writes.broken = {"pickup_access.json"} | (set() if put_back else {GUARD})
            raise private_dir.PrivateDirError("同步失敗")

    with monkeypatch.context() as patched:
        patched.setattr(private_dir, "replace_file", replaced_then_failed)
        with pytest.raises(OSError, match="沒有開放任何取件"):
            open_shown()
    assert not used.usable(used.codes[A]) and pickup_access.status()["unconfirmed"] is not put_back
    writes.broken = set()
    assert pickup_access.retry_save() and not pickup_access.status()["unconfirmed"]
    used.restart()
    assert not used.usable(used.codes[A]) and open_shown() == 1 and used.usable(used.codes[A])


def test_every_entrance_refuses_the_old_code_and_accepts_the_new_one(desk):
    client, name, old = desk.admin, desk.names["active"], desk.codes["active"]
    grant(client.cookies["pb_session"], step_up.REISSUE)
    assert desk.usable(old)
    unknown = {key: (response.status_code, response.text.replace("NQSUCH", "?")) for key, response in _public("NQSUCH").items()}
    line = _line(desk, "NQSUCH")

    def refused(code):
        _forget_attempts()
        entrances = _public(code) | {"縮圖": TestClient(main.app).get(f"/api/photo/{code}/thumb"),
                                     "已取件": TestClient(main.app).get(f"/api/photo/{code}?dl=1")}
        assert {response.status_code for response in entrances.values()} == {404}
        assert all("no-store" in entrances[key].headers["cache-control"] for key in ("取件頁", "下載", "縮圖", "已取件"))
        for key in ("輸入取件碼", "下載"):
            assert (404, entrances[key].text.replace(code, "?")) == unknown[key]
        _forget_attempts()
        assert _line(desk, code) == line

    new = _send(client, "reissue", name).json()["code"]
    refused(old)
    _forget_attempts()
    assert {response.status_code for response in _public(new).values()} == {200} and new in _line(desk, new)
    assert _send(client, "revoke", name).status_code == 200
    refused(new)
    refused(old)


def test_revoking_hides_the_photo_from_the_gallery_unless_told_otherwise(desk, monkeypatch):
    names = {state: desk.names[state] for state in ("active", "held", "changed")}
    assert _send(desk.admin, "revoke", names["active"]).json()["gallery_hidden"] is True
    assert _send(desk.admin, "revoke", names["held"], hide_gallery=False).json()["gallery_hidden"] is False
    assert site_settings.load_gallery_hidden() == {names["active"]}
    _send(desk.admin, "reissue", names["active"], _proof(desk.admin))  # 補發不會重新公開
    assert site_settings.load_gallery_hidden() == {names["active"]}

    def fail(_names):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(site_settings, "_save_gallery_hidden", fail)
    answer = _send(desk.admin, "revoke", names["changed"]).json()
    assert answer["revoked"] == 1 and not answer["gallery_hidden"] and "沒有從公開相簿隱藏" in answer["gallery_error"]


def test_old_request_does_not_change_the_gallery_again(desk):
    """已經停用、之後由別人決定繼續公開：重新送出的舊要求不能再把它隱藏，也不能說已經隱藏。"""
    name = desk.names["active"]
    version = _version(name)
    assert _send(desk.admin, "revoke", name, hide_gallery=False).json()["gallery_error"] is None
    again = _send(desk.admin, "revoke", name, version=version).json()
    assert (again["revoked"], again["already"], again["gallery_hidden"]) == (0, 1, False) and "先前已經停用" in again["gallery_error"]
    assert _send(desk.admin, "revoke", name).json()["gallery_hidden"] is False  # 用目前的版本重複送出也一樣
    assert not site_settings.load_gallery_hidden()


def test_batch_sent_again_does_not_undo_a_later_gallery_decision(desk):
    """原本就已停用的照片混在批次裡：重送時不能把後來決定公開的再隱藏。"""
    active, revoked = desk.names["active"], desk.names["revoked"]
    photos = _targets(active, revoked)
    assert _send(desk.admin, "revoke-selected", photos=photos, proof=_proof(desk.admin)).status_code == 200
    for name in (active, revoked):
        site_settings.set_gallery_hidden(name, False)
    again = _send(desk.admin, "revoke-selected", photos=photos, proof=_proof(desk.admin)).json()
    assert (again["revoked"], again["already"], again["gallery_hidden"]) == (0, 2, False) and not site_settings.load_gallery_hidden()


def test_gallery_and_pickup_stay_independent(desk, monkeypatch):
    """不勾選時，停用取件的照片仍然在公開相簿；隱藏的照片仍然可以取件。"""
    monkeypatch.setattr(site_settings, "load_gallery_config", lambda: {"enabled": True, "watermark_text": ""})
    active, held = desk.names["active"], desk.names["held"]
    _send(desk.admin, "revoke", held, hide_gallery=False)
    site_settings.set_gallery_hidden(active, True)
    listed = set(TestClient(main.app).get("/api/gallery").json()["photos"])
    assert held in listed and active not in listed and desk.usable(desk.codes["active"])


def test_no_code_or_link_reaches_the_logs_or_the_audit_log(desk, staff, caplog):  # noqa: F811
    client = desk.admin
    codes = list(desk.codes.values())
    codes.append(_send(client, "reissue", desk.names["held"], _proof(client)).json()["code"])
    _send(staff, "revoke", desk.names["held"])
    _send(client, "revoke", desk.names["active"], version="0" * 32)
    _send(client, "revoke-selected", photos=_targets(desk.names["active"], desk.names["expired"]), proof=_proof(client))
    codes.append(_send(client, "reissue", desk.names["active"], _proof(client)).json()["code"])
    _send(client, "reissue", desk.names["expired"], _proof(client))
    entries = client.get("/api/admin/audit-log").json()
    audit = json.dumps(entries, ensure_ascii=False)
    assert "補發取件碼" in audit and "批次停用" in audit
    hidden = [*codes, "/download/", *(photo["sha256"] for photo in pickup_access._data.photos.values() if photo["sha256"]),
              *pickup_access._data.grants]
    assert not [text for text in hidden if text in audit + caplog.text]


@pytest.mark.parametrize("flag", ["maintenance_active", "reset_active"])
def test_nothing_changes_during_a_restore_or_reset(desk, monkeypatch, flag):
    grant(desk.admin.cookies["pb_session"], step_up.REISSUE)
    token, name = desk.admin.get("/api/auth/csrf").json()["token"], desk.names["active"]
    monkeypatch.setattr(app_state, flag, True)
    for path in ("revoke", "reissue"):
        refused = desk.admin.post(f"{PICKUP}/{path}", json={"filename": name, "version": _version(name)}, headers={"X-CSRF-Token": token})
        assert refused.status_code in (409, 503), refused.text
    assert _usable_codes(desk, name) == {desk.codes["active"]}


def test_deleting_and_revoking_at_once_leaves_consistent_records(many):
    """實際的刪除流程與停用、補發同時進行：檔案、授權檔與副本一致。"""
    names = many.many[:20]
    targets = {name: _version(name) for name in names}

    async def scenario():
        loop = asyncio.get_running_loop()

        def quietly(action, *args):
            try:
                action(*args)
            except pickup_access.ChangedError:
                pass

        def delete(name):
            (config.INCOMING_DIR / name).unlink()
            pickup_codes.forget_codes([name])

        await asyncio.gather(
            *(loop.run_in_executor(None, delete, name) for name in names[::2]),
            *(loop.run_in_executor(None, quietly, pickup_access.revoke, {name: targets[name]}) for name in names),
            *(loop.run_in_executor(None, quietly, pickup_codes.reissue, name, targets[name], False) for name in names))

    asyncio.run(scenario())
    files = {photo["file"] for photo in many.access()["photos"].values()}
    assert not files & set(names[::2]) and set(names[1::2]) <= files
    assert many.codes_file() == pickup_codes.code_by_file
    for name in names[1::2]:
        assert len(_usable_codes(many, name)) <= 1
