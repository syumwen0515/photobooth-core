"""應急紀錄格式原型的測試：損壞與不一致的輸入、兩區的先後關係，以及隨機故障。原型沒有接到產品。"""
import hashlib
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "ntfs_check"))
import emergency_format as fmt  # noqa: E402
import format_checks as checks  # noqa: E402
from format_checks import FILLER, GENERATION, GRANTS, SESSIONS, STORE, Disk  # noqa: E402

RUN, SHA = b"R" * 16, b"a" * 32
FULL = fmt.Pending({GRANTS[1]: fmt.Revoked()}, {GRANTS[0]: fmt.Terms(SESSIONS[0], 5)}, {SESSIONS[0]: fmt.Session(9, 7, 2)})
ONE = fmt.Pending({GRANTS[0]: fmt.Revoked()})


def area(kind=fmt.PENDING, seq=3, pending=FULL, **more):
    values = {"generation": GENERATION, "store": STORE, "restrictions": 5, "openings": 0} | more
    return fmt.Area(kind, seq=seq, pending=pending if kind == fmt.PENDING else fmt.Pending(), **values)


def resealed(raw: bytes, at: int, value: bytes) -> bytes:
    """改掉內容之後重算檢查碼：只剩內容本身的檢查擋得住。"""
    changed = bytearray(raw)
    changed[at:at + len(value)] = value
    length = int.from_bytes(changed[124:128], "little")
    body = bytes(changed[fmt.HEADER_BYTES:fmt.HEADER_BYTES + length])
    changed[128:160] = hashlib.sha256(bytes(changed[:128]) + body).digest()
    return bytes(changed)


def reason(raw: bytes) -> str:
    found = fmt.decode_area(raw)
    assert isinstance(found, fmt.Problem)
    return found.reason


def test_what_was_written_is_read_back():
    found = fmt.decode_area(fmt.encode_area(area()))
    assert found._replace(digest=b"") == area()
    mark = fmt.RunMark(fmt.CLOSED, fmt.HELD_UNKNOWN, GENERATION, RUN, 4, 5, SHA)
    assert fmt.decode_run(fmt.encode_run(mark)) == mark


@pytest.mark.parametrize("raw", [b"", b"P", bytes(95), bytes(159)])
def test_inputs_shorter_than_the_header_are_reported(raw):
    assert reason(raw) == fmt.TRUNCATED and fmt.decode_run(raw) == fmt.Problem(fmt.TRUNCATED)


def test_every_truncation_and_every_changed_bit_is_reported():
    assert checks.damaged_inputs(20) == {"截斷": 2 * (fmt.BLOCK + 1), "改變一個位元": (248 + 176) * 8, "任意內容的整個檔案": 20}


@pytest.mark.parametrize("at, value, expected", [
    (0, b"XXXXXXXX", fmt.NOT_OURS),
    (8, b"\x04\x00", fmt.NEWER_VERSION), (8, b"\x02\x00", fmt.NEWER_VERSION), (8, b"\x01\x00", fmt.NEWER_VERSION),
    (10, b"\x60\x00", fmt.BAD_LENGTH),            # 標頭長度
    (12, b"\x09\x00", fmt.UNSUPPORTED),           # 種類
    (14, b"\x01\x00", fmt.UNSUPPORTED),           # 旗標
    (112, b"\x02\x00\x00\x00", fmt.BAD_LENGTH),   # 停用筆數
    (116, b"\xff\xff\xff\xff", fmt.BAD_LENGTH),   # 期限筆數
    (32, bytes(8), fmt.BAD_VALUE),                # 操作版本是 0
    (40, b"\x03" + bytes(7), fmt.BAD_VALUE),      # 另一區不可能和這一區一樣新
    (12, b"\x02\x00", fmt.BAD_VALUE),             # 註明已清空，卻還有內容
    (160 + 12, b"\x07", fmt.BAD_VALUE),           # 停用原因
    (160 + 13, b"\x01", fmt.UNSUPPORTED),         # 停用的旗標
    (176 + 16, b"\xfe" + b"\xff" * 7, fmt.BAD_VALUE),  # 期限小於 -1
    (176 + 28, b"\x01", fmt.UNSUPPORTED),         # 期限的旗標
    (208 + 8, b"\x63", fmt.BAD_VALUE),            # 取件期限不等於結束時間加寬限期
    (208 + 32, b"\x02", fmt.UNSUPPORTED),         # 場次的旗標
    (208, bytes(8), fmt.BAD_VALUE),               # 不限期限的場次不會被停用或縮短
])
def test_wrong_fields_are_reported_even_with_a_correct_digest(at, value, expected):
    assert reason(resealed(fmt.encode_area(area()), at, value)) == expected


def test_a_length_that_does_not_fit_is_reported_before_reading_it():
    raw = bytearray(fmt.encode_area(area()))
    raw[124:128] = b"\xff" * 4
    assert reason(bytes(raw)) == fmt.BAD_LENGTH


def test_duplicate_ids_are_reported():
    two = fmt.encode_area(area(pending=fmt.Pending({GRANTS[0]: fmt.Revoked(), GRANTS[1]: fmt.Revoked()})))
    assert reason(resealed(two, 160 + 16, GRANTS[0])) == fmt.DUPLICATE
    assert reason(resealed(two, 160 + 16, bytes(8))) == fmt.DUPLICATE  # 沒有依序排列
    both = fmt.encode_area(area())
    assert reason(resealed(both, 160, GRANTS[0])) == fmt.DUPLICATE     # 同時出現在停用與期限


def test_a_stop_wins_over_a_deadline_of_the_same_photo():
    pending = fmt.Pending({GRANTS[0]: fmt.Revoked()}, {GRANTS[0]: fmt.Terms(SESSIONS[0], 5)})
    assert fmt.decode_area(fmt.encode_area(area(pending=pending))).pending == ONE


def test_capacity_and_overflow():
    size = fmt.capacity()
    assert size == {"header": 160, "room": 28512, "revoked": 1782, "terms": 891, "sessions": 712}
    fits = fmt.Pending({number.to_bytes(8, "big"): fmt.Revoked() for number in range(1, size["revoked"] + 1)})
    assert fmt.decode_area(fmt.encode_area(area(pending=fits))).pending == fits
    fits.revoked[b"one more"] = fmt.Revoked()
    full = fmt.decode_area(fmt.encode_area(area(pending=fits)))
    assert full.kind == fmt.SCOPE_UNKNOWN and full.pending.empty()
    batch = [number.to_bytes(8, "big") for number in range(1, 1001)]
    mixed = fmt.Pending(dict.fromkeys(batch[:500], fmt.Revoked()), dict.fromkeys(batch[500:], fmt.Terms(SESSIONS[0])))
    assert fmt.decode_area(fmt.encode_area(area(pending=mixed))).pending == mixed


# ── 啟動時的判斷 ──

def file_with(first, second, marks=None, size=fmt.FILE_BYTES):
    """兩區的內容；是 Area 時補上連結。"""
    content = bytearray(FILLER)
    raws = []
    for item in (first, second):
        raws.append(fmt.encode_area(item) if isinstance(item, fmt.Area) else item)
    for offset, raw in zip(fmt.AREA_OFFSETS, raws):
        content[offset:offset + len(raw)] = raw
    for offset, mark in zip(fmt.RUN_OFFSETS, marks or (closed(), closed())):
        raw = fmt.encode_run(mark) if isinstance(mark, fmt.RunMark) else mark
        content[offset:offset + len(raw)] = raw
    return bytes(content[:size])


def closed(**more):
    return fmt.RunMark(fmt.CLOSED, fmt.NOT_HELD, GENERATION, RUN, 1, 0, SHA)._replace(**more)


def after(older, **more):
    """接在 older 之後寫入另一區的內容。"""
    read = fmt.decode_area(fmt.encode_area(older))
    return area(**{"seq": older.seq + 1, "other_seq": older.seq, "other_digest": read.digest[:16]} | more)


def judged(content, restrictions=5, openings=0, sessions=SESSIONS, store=STORE):
    return fmt.judge(content, fmt.Access(store, restrictions, openings, SHA, sessions), GENERATION)


def emptied():
    first = area(fmt.CLEARED, 4)
    return first, after(first, kind=fmt.CLEARED)


def reasons(verdict):
    return {problem.reason for problem in verdict.problems}


def test_only_a_normal_close_opens():
    assert judged(file_with(*emptied())) == fmt.Verdict(fmt.NOT_HELD, latest=judged(file_with(*emptied())).latest)
    new = fmt.new_file(GENERATION, STORE, RUN, FILLER)
    assert judged(new, 0).hold == fmt.HELD_UNKNOWN  # 剛建立是執行中


@pytest.mark.parametrize("marks", [
    (closed(state=fmt.RUNNING), closed(state=fmt.RUNNING)),
    (closed(), closed(state=fmt.RUNNING)), (closed(), closed(run=b"S" * 16)), (closed(), b"\0" * 4096), (b"", b""),
    (closed(access=b"b" * 32),) * 2, (closed(generation=b"H" * 16),) * 2,
])
def test_anything_else_is_held(marks):
    assert judged(file_with(*emptied(), marks)).hold == fmt.HELD_UNKNOWN


def test_a_hold_stays_after_a_normal_close():
    for hold in (fmt.HELD_RECOVERABLE, fmt.HELD_UNKNOWN):
        assert judged(file_with(*emptied(), (closed(hold=hold),) * 2)).hold == hold


@pytest.mark.parametrize("content", [None, b"", b"x", bytes(fmt.FILE_BYTES), bytes(fmt.FILE_BYTES - 1), bytes(fmt.FILE_BYTES + 1)])
def test_missing_files_and_wrong_sizes_are_held(content):
    assert judged(content).hold == fmt.HELD_UNKNOWN and judged(content).problems


def stopped(newest, **more):
    read = fmt.decode_area(fmt.encode_area(newest))
    return (closed(state=fmt.STOPPED_WITH_PENDING, pending_seq=read.seq, pending_digest=read.digest, restrictions=read.restrictions)._replace(**more),) * 2


def test_a_controlled_stop_with_pending_changes_is_recoverable():
    older = area(fmt.CLEARED, 4, restrictions=4)
    newest = after(older)
    found = judged(file_with(older, newest, stopped(newest)), restrictions=4)
    assert found.hold == fmt.HELD_RECOVERABLE and found.pending == FULL and not found.problems
    assert judged(file_with(older, newest, stopped(newest, hold=fmt.HELD_UNKNOWN)), 4).hold == fmt.HELD_UNKNOWN
    assert judged(file_with(older, newest, stopped(newest, pending_seq=4)), 4).hold == fmt.HELD_UNKNOWN
    assert judged(file_with(older, newest), 4).hold == fmt.HELD_UNKNOWN  # 註明正常關閉，卻還有待處理


CLEAR_4 = area(fmt.CLEARED, 4, restrictions=4)
PENDING_4 = area(seq=4)
RUNNING = (closed(state=fmt.RUNNING),) * 2


# ── 完整恢復（A）的證據：全部成立才是 A，其他一律是 B ──

NEWEST = after(CLEAR_4)
GOOD = stopped(NEWEST)


def stopped_file(marks=GOOD, first=CLEAR_4, second=NEWEST, restrictions=4, **access):
    found = fmt.judge(file_with(first, second, marks), fmt.Access(**{"store": STORE, "restrictions": restrictions, "openings": 0, "sha256": SHA,
                                                                    "sessions": SESSIONS} | access), GENERATION)
    assert found.hold != fmt.NOT_HELD  # A 與 B 都維持暫停
    return found


def test_all_evidence_together_is_recoverable():
    found = stopped_file()
    assert (found.hold, found.cause, found.problems, found.pending) == (fmt.HELD_RECOVERABLE, fmt.RECOVERABLE, (), FULL)
    saved = stopped_file(restrictions=5)  # 授權檔已經包含最後一次收緊：不用再套用，仍然是完整的
    assert saved.hold == fmt.HELD_RECOVERABLE and saved.pending.empty()


@pytest.mark.parametrize("changes, expected, applied", [
    ({"sha256": b"b" * 32}, fmt.ACCESS_CHANGED, True),
    ({"sha256": b"b" * 32, "restrictions": 5}, fmt.ACCESS_CHANGED, False),
    ({"marks": stopped(NEWEST, access=b"b" * 32)}, fmt.ACCESS_CHANGED, True),
    ({"marks": stopped(NEWEST, generation=b"H" * 16)}, fmt.OTHER_GENERATION, True),
    ({"first": area(fmt.CLEARED, 4, restrictions=4, generation=b"H" * 16)}, fmt.OTHER_GENERATION, False),
    ({"marks": stopped(NEWEST, pending_seq=4)}, fmt.PENDING_CHANGED, True),
    ({"marks": stopped(NEWEST, pending_digest=b"z" * 32)}, fmt.PENDING_CHANGED, True),
    ({"second": after(CLEAR_4, kind=fmt.CLEARED)}, fmt.PENDING_CHANGED, False),
    ({"marks": (GOOD[0], GOOD[0]._replace(seq=2))}, fmt.MARKS_DIFFER, True),
    ({"marks": (GOOD[0], GOOD[0]._replace(run=b"S" * 16))}, fmt.MARKS_DIFFER, True),
    ({"marks": (GOOD[0], GOOD[0]._replace(state=fmt.RUNNING))}, fmt.MARKS_DIFFER, True),
    ({"marks": (GOOD[0], b"\0" * 4096)}, fmt.NOT_OURS, True),
    ({"marks": stopped(NEWEST, restrictions=6)}, fmt.NOT_COMPLETE, True),
    ({"restrictions": 6}, fmt.NOT_COMPLETE, False),
    ({"first": b"\0" * 4096}, fmt.NOT_OURS, True),
    ({"store": b"other---"}, fmt.WRONG_STORE, False),
    ({"openings": 1}, fmt.LATER_OPENING, False),
    ({"sessions": ()}, fmt.BAD_SESSION, False),
])
def test_any_missing_evidence_is_not_recoverable(changes, expected, applied):
    found = stopped_file(**changes)
    assert found.hold == fmt.HELD_UNKNOWN and found.cause == fmt.INCONSISTENT and expected in reasons(found)
    assert found.pending == (FULL if applied else fmt.Pending())  # 能證明屬於這份授權的收緊仍然套用


def test_a_running_mark_has_no_evidence_but_is_not_an_inconsistency():
    found = stopped_file(marks=RUNNING)
    assert (found.hold, found.cause, found.problems) == (fmt.HELD_UNKNOWN, fmt.INTERRUPTED, ())


def test_stopping_again_never_turns_unknown_into_recoverable():
    found = stopped_file(marks=stopped(NEWEST, hold=fmt.HELD_UNKNOWN))
    assert (found.hold, found.cause, found.pending) == (fmt.HELD_UNKNOWN, fmt.EARLIER, FULL)
    cleared = judged(file_with(*emptied(), (closed(hold=fmt.HELD_UNKNOWN),) * 2))
    assert (cleared.hold, cleared.cause) == (fmt.HELD_UNKNOWN, fmt.EARLIER)


def test_a_normal_close_reports_why_it_is_not_clean():
    changed = judged(file_with(*emptied(), (closed(access=b"b" * 32),) * 2))
    assert reasons(changed) == {fmt.ACCESS_CHANGED}
    assert reasons(judged(file_with(CLEAR_4, NEWEST), 4)) == {fmt.NOT_CLEARED}


# ── 恢復取件的提交點 ──

def test_nothing_opens_before_the_commit_point():
    rows = checks.confirmations()
    order = {name: number for number, name in enumerate(checks.CONFIRM_STEPS)}
    assert {row["步驟"] for row in rows} == set(order) and len(rows) == 36
    for row in rows:
        committed = order[row["步驟"]] > order[checks.OPEN] or (row["步驟"], row["中斷"]) == (checks.OPEN, checks.AFTER)
        assert row["曾經開放取件"] == committed, row
        if committed:
            assert row["授權已完整保存"] and (row["已清空的區"], row["解除標記的格"]) == (2, 2)
            assert row["操作紀錄"][:2] == [checks.START, checks.DECISION]
        assert row["重新啟動後"] == "B" and row["停用仍然有效"], row  # 執行中斷電一律要重新確認


def test_only_the_result_record_may_fail_after_opening():
    opened = [row for row in checks.confirmations() if row["記憶體開放取件"]]
    assert [(row["步驟"], row["中斷"]) for row in opened] == [(checks.RESULT, checks.FAILED)]


@pytest.mark.parametrize("skipped", [checks.START, checks.DECISION])
def test_the_model_notices_a_missing_record(monkeypatch, skipped):
    real = checks.Host._record
    monkeypatch.setattr(checks.Host, "_record", lambda self, kind: True if kind == skipped else real(self, kind))
    with pytest.raises(AssertionError, match="操作紀錄"):
        checks.confirmations()


def test_the_model_notices_opening_without_clearing(monkeypatch):
    monkeypatch.setattr(checks.Host, "_clear", lambda _self: True)
    with pytest.raises(AssertionError, match="沒有清空"):
        checks.confirmations()


# ── 操作版本 ──

def test_a_failed_write_leaves_a_gap_that_the_link_still_proves():
    disk = Disk(fmt.new_file(GENERATION, STORE, RUN, FILLER))
    journal = fmt.Journal(disk, GENERATION, STORE, RUN)
    disk.plan = (1, checks.FAILED)
    with pytest.raises(OSError):
        journal.note(ONE, 1, 0)
    journal.note(FULL, 2, 0)
    areas = [fmt.decode_area(bytes(disk.content[at:at + fmt.AREA_BYTES])) for at in fmt.AREA_OFFSETS]
    assert sorted(item.seq for item in areas) == [2, 4]  # 3 已經用掉
    newest, problems = fmt.latest_area(tuple(areas), GENERATION)
    assert (newest.seq, newest.other_seq, newest.pending, problems) == (4, 2, FULL, ())


def test_consecutive_numbers_without_the_link_are_not_accepted():
    newest, problems = fmt.latest_area(tuple(fmt.decode_area(fmt.encode_area(item)) for item in (PENDING_4, area(seq=5, other_seq=3))), GENERATION)
    assert newest is None and [problem.reason for problem in problems] == [fmt.BROKEN_LINK]


@pytest.mark.parametrize("when, next_seq, kept", [(checks.HALF, 3, 2), (checks.AFTER, 4, 3)])
def test_the_version_after_a_restart_comes_from_valid_areas(when, next_seq, kept):
    """寫到一半的版本沒有有效內容，可以再用；實際寫完整的，即使沒有回報成功，也不會再用。"""
    disk = Disk(fmt.new_file(GENERATION, STORE, RUN, FILLER))
    disk.plan = (1, when)
    with pytest.raises(checks.Crash):
        big = fmt.Pending({number.to_bytes(8, "big"): fmt.Revoked() for number in range(1, 900)})
        fmt.Journal(disk, GENERATION, STORE, RUN).note(big, 1, 0)
    disk.plan = None
    journal = fmt.Journal(disk, GENERATION, STORE, b"2" * 16)
    assert journal.seq == kept
    journal.note(ONE, 2, 0)
    assert journal.seq == next_seq
    newest, _problems = fmt.latest_area(tuple(journal.areas), GENERATION)
    assert newest.pending == ONE and newest.other_seq == kept


@pytest.mark.parametrize("swap", [False, True], ids=["A 區在前", "B 區在前"])
@pytest.mark.parametrize("first, second, restrictions, expected, problem", [
    # 待處理之後已經清空：舊的一區不再套用
    (PENDING_4, after(PENDING_4, kind=fmt.CLEARED), 5, fmt.Pending(), None),
    # 清空之後又有待處理，授權檔還沒跟上：套用
    (CLEAR_4, after(CLEAR_4), 4, FULL, None),
    # 已經保存但還沒清空：次數已經跟上，不再套用
    (CLEAR_4, after(CLEAR_4), 5, fmt.Pending(), None),
    # 最新的清空讀不出來：看得到待處理，但不能當成全部
    (PENDING_4, b"\0" * 4096, 4, FULL, fmt.NOT_OURS),
    (PENDING_4, b"\0" * 4096, 5, fmt.Pending(), fmt.NOT_OURS),
    # 相同版本但內容不同
    (PENDING_4, area(seq=4, pending=ONE), 4, fmt.Pending(), fmt.CONFLICT),
    # 不是接著另一區寫的
    (PENDING_4, area(fmt.CLEARED, 9), 4, fmt.Pending(), fmt.BROKEN_LINK),
    (PENDING_4, after(PENDING_4, kind=fmt.CLEARED, other_digest=b"z" * 16), 4, fmt.Pending(), fmt.BROKEN_LINK),
    # 世代不同
    (area(seq=4, generation=b"H" * 16), after(PENDING_4), 4, fmt.Pending(), fmt.OTHER_GENERATION),
    # 清空時已經保存的授權檔變舊了
    (PENDING_4, after(PENDING_4, kind=fmt.CLEARED), 4, fmt.Pending(), fmt.OLDER_ACCESS),
])
def test_two_areas(first, second, restrictions, expected, problem, swap):
    found = judged(file_with(*((second, first) if swap else (first, second)), (closed(state=fmt.RUNNING),) * 2), restrictions)
    assert found.hold == fmt.HELD_UNKNOWN and found.pending == expected
    assert reasons(found) == ({problem} if problem else set())


def test_a_later_opening_is_never_overwritten():
    """放寬之前一定會清空兩區；仍然看到放寬之前的待處理，就是不一致。"""
    found = judged(file_with(CLEAR_4, after(CLEAR_4), RUNNING), restrictions=4, openings=1)
    assert found.hold == fmt.HELD_UNKNOWN and found.pending.empty() and reasons(found) == {fmt.LATER_OPENING}


def test_another_store_and_unknown_sessions_are_not_applied():
    content = file_with(CLEAR_4, after(CLEAR_4), RUNNING)
    assert reasons(judged(content, 4, store=b"other---")) == {fmt.WRONG_STORE}
    for sessions in ((), SESSIONS[1:]):
        found = judged(content, 4, sessions=sessions)
        assert reasons(found) == {fmt.BAD_SESSION} and found.pending.empty() and found.hold == fmt.HELD_UNKNOWN


def test_a_new_run_keeps_the_pending_changes_of_earlier_runs():
    """執行代號不同、世代相同：跨過幾次重新啟動都還在，直到保存並清空。"""
    content = bytearray(fmt.new_file(GENERATION, STORE, RUN, FILLER))
    disk = Disk(bytes(content))
    fmt.Journal(disk, GENERATION, STORE, RUN).note(ONE, 1, 0)
    for run in (b"2" * 16, b"3" * 16):
        found = judged(bytes(disk.content), 0)
        assert found.pending == ONE
        journal = fmt.Journal(disk, GENERATION, STORE, run)
        assert not journal.cleared()
    journal.clear(1, 0)
    assert journal.cleared() and judged(bytes(disk.content), 1).pending.empty()


# ── 寫入與讀回 ──

@pytest.mark.parametrize("most", [1, 100, 4096, None])
def test_partial_writes_and_reads_are_continued(most):
    disk = Disk(FILLER)
    disk.most = most
    raw = fmt.encode_area(area())
    fmt.store(disk, fmt.AREA_OFFSETS[1], raw)
    assert fmt.decode_area(fmt.read_at(disk, fmt.AREA_OFFSETS[1], fmt.AREA_BYTES)).pending == FULL


def test_a_write_that_stops_or_reads_back_differently_is_not_done():
    class Stuck(Disk):
        def write(self, data):
            return 0

    class Lying(Disk):
        def write(self, data):
            return len(data)

    for disk in (Stuck(FILLER), Lying(FILLER)):
        with pytest.raises(fmt.ShortError):
            fmt.store(disk, 0, fmt.encode_area(area()))


def test_a_failed_clear_is_not_reported_as_cleared():
    disk = Disk(fmt.new_file(GENERATION, STORE, RUN, FILLER))
    journal = fmt.Journal(disk, GENERATION, STORE, RUN)
    assert journal.cleared()
    journal.note(ONE, 1, 0)
    disk.rng, disk.fail = random.Random(1), 1
    with pytest.raises(OSError):
        journal.clear(1, 0)
    assert not journal.cleared()
    disk.fail = 0
    journal.clear(1, 0)
    assert journal.cleared() and judged(bytes(disk.content), 1).pending.empty()


# ── 隨機故障 ──

def test_random_torn_writes_never_mix():
    found = checks.torn_areas(500)
    assert found["完整的新內容"] and found["完整的舊內容"] and found[fmt.BAD_DIGEST]


def test_random_lifetimes_reach_every_result():
    found = checks.lifetimes(1500)
    assert all(found.get(name) for name in ("正常", "可以完整恢復", "可能有遺失", "確實有遺失，已經暫停", "完成放寬", "正常關閉", "admin 確認", "途中斷電"))


def test_the_model_notices_a_wrong_rule(monkeypatch):
    """把「執行中斷電」當成正常，模型一定要發現。"""
    real = fmt.judge
    monkeypatch.setattr(fmt, "judge", lambda *args: real(*args)._replace(hold=fmt.NOT_HELD))
    with pytest.raises(AssertionError):
        checks.lifetimes(200)
