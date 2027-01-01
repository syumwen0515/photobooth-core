"""NTFS 驗證工具的安全條件與報告。真正的 Windows 結果由工具在測試磁碟上產生，這裡不能代替。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "ntfs_check" / "ntfs_check.py"
sys.path.insert(0, str(TOOL.parent))
import emergency_format as fmt  # noqa: E402
import ntfs_check as tool  # noqa: E402

VHDX = Path("/work/photobooth-ntfs-test.vhdx")
STATE = {"tool": "photobooth-ntfs-check", "token": "a" * 32, "letter": "T", "mib": 256}


def good():
    return {
        "volume": {"label": tool.LABEL, "file_system": "NTFS", "serial": 1, "total": 255 * tool.MIB},
        "disk": {"bus": "File Backed Virtual", "location": str(VHDX), "boot": False, "system": False, "size": 256 * tool.MIB},
        "marker": {"token": "a" * 32},
    }


def problem(found, state=STATE, protected=("C", "D")):
    return tool.target_problem(state, VHDX, found["volume"], found["disk"], found["marker"], list(protected))


def test_only_the_disk_made_by_the_tool_is_accepted():
    assert problem(good()) is None


@pytest.mark.parametrize("part, name, value", [
    ("disk", "bus", "NVMe"), ("disk", "bus", "SATA"), ("disk", "location", "/work/other.vhdx"), ("disk", "location", None),
    ("disk", "boot", True), ("disk", "system", True), ("disk", "size", 512 * tool.MIB), ("volume", "total", 300 * tool.MIB),
    ("volume", "label", "DATA"), ("volume", "file_system", "ReFS"), ("marker", "token", "b" * 32),
])
def test_any_difference_from_the_test_disk_is_refused(part, name, value):
    found = good()
    found[part][name] = value
    assert problem(found)


def test_missing_marker_and_protected_drives_are_refused():
    assert problem(good() | {"marker": None})
    assert problem(good(), protected=("C", "T"))


def test_signs_of_a_production_host(tmp_path):
    assert tool.production_signs(tmp_path, {}, []) == []
    assert tool.production_signs(tmp_path, {"PRODUCTION_MODE": "true"})
    assert tool.production_signs(tmp_path, {}, ["photobooth"])
    (tmp_path / ".photobooth-secrets").mkdir()
    assert tool.production_signs(tmp_path, {})
    (tmp_path / "storage").mkdir()
    (tmp_path / "storage" / "accounts.json").write_text("{}")
    assert len(tool.production_signs(tmp_path, {})) == 2


@pytest.mark.parametrize("command", ["prepare", "run", "cleanup"])
def test_disk_commands_need_an_explicit_confirmation(command, tmp_path, capsys):
    work = tmp_path / "work"
    report = ["--report", str(tmp_path / "report")] if command == "run" else []
    assert tool.main([command, "--work", str(work), *report]) == 2
    assert "--disposable-test-machine" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(tool.WINDOWS, reason="其他系統才拒絕")
def test_disk_commands_are_refused_outside_windows(tmp_path, capsys):
    assert tool.main(["prepare", "--work", str(tmp_path / "work"), "--disposable-test-machine"]) == 2
    assert "不能代替 Windows 實測" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_the_default_command_only_explains(tmp_path):
    done = subprocess.run([sys.executable, "-I", str(TOOL)], capture_output=True, encoding="utf-8", cwd=tmp_path)
    assert done.returncode == 0 and "沒有寫入任何檔案" in done.stdout
    assert list(tmp_path.iterdir()) == []


def test_preparing_keeps_room_on_the_host_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(tool.shutil, "disk_usage", lambda _path: tool.shutil._ntuple_diskusage(10 ** 12, 0, tool.HOST_RESERVE + 200 * tool.MIB))
    tool.require_room(tmp_path, 200 * tool.MIB)
    with pytest.raises(tool.Refused):
        tool.require_room(tmp_path, 201 * tool.MIB)


@pytest.mark.parametrize("mib", [0, tool.MIN_MIB - 1, tool.MAX_MIB + 1])
def test_size_limits_of_the_test_disk(tmp_path, mib):
    with pytest.raises(tool.Refused):
        tool.prepare(tmp_path / "work", mib)
    assert list(tmp_path.iterdir()) == []


def test_work_folder_must_be_empty_and_outside_the_program(tmp_path):
    (tmp_path / "photo.jpg").write_bytes(b"x")
    with pytest.raises(tool.Refused):
        tool.prepare(tmp_path, 256)
    with pytest.raises(tool.Refused):
        tool.prepare(tool.BACKEND / "ntfs-work", 256)
    assert not (tool.BACKEND / "ntfs-work").exists()


def test_the_disk_script_only_selects_the_new_file():
    script = tool.create_script(VHDX, 256, "T")
    assert script[0].endswith("type=fixed") and script[1] == f'select vdisk file="{VHDX}"'
    assert not any(line.startswith(("select disk", "select volume", "clean")) for line in script)


@pytest.mark.parametrize("content", [None, "", "{", "[]", "{}", json.dumps(STATE | {"letter": "C"}), json.dumps(STATE | {"letter": "TT"}),
                                     json.dumps(STATE | {"tool": "other"}), json.dumps(STATE | {"mib": "256"})])
def test_cleanup_does_nothing_without_a_valid_record(tmp_path, content):
    (tmp_path / tool.VHDX_NAME).write_bytes(b"keep")
    if content is not None:
        (tmp_path / tool.STATE_NAME).write_text(content)
    with pytest.raises(tool.Refused):
        tool.cleanup(tmp_path)
    assert (tmp_path / tool.VHDX_NAME).read_bytes() == b"keep"


def test_cleanup_after_an_interrupted_preparation(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / tool.STATE_NAME).write_text(json.dumps(STATE))
    (work / "diskpart.txt").write_text("")
    tool.cleanup(work)  # 還沒有建立 VHDX 就中斷
    assert not work.exists()


def simulate(folder, *more):
    return tool.main(["simulate", "--report", str(folder), "--kills", "5", "--timings", "10", *more])


def test_a_simulation_never_looks_like_a_windows_result(tmp_path):
    assert simulate(tmp_path / "report") == 3
    summary = json.loads((tmp_path / "report/ntfs-check.json").read_text(encoding="utf-8"))
    status = {name: {row["status"] for row in summary["results"] if row["item"] == name} for name in (*tool.ITEMS, "N7")}
    assert status["N6"] == status["N8"] == {tool.SHORT} and summary["qualified"] is False
    assert all(status[name] == {tool.NOT_RUN} for name in ("N1", "N2", "N3", "N4", "N5", "N7"))
    assert {row["evidence"] for row in summary["results"]} == {None, tool.SIMULATED}
    assert all(summary["evidence"][name] == tool.NOT_RUN for name in ("Windows NTFS 實測", "Windows 正式服務環境", "實體 SSD 斷電測試"))
    assert summary["not_verified"] and summary["stopped"] is None
    lines = [json.loads(line) for line in (tmp_path / "report/ntfs-check.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lines == [summary["environment"], *summary["results"]]
    timing = next(row for row in summary["results"] if row["item"] == "N8")["timings_ms"]
    assert {"樣本數", "P50", "P95", "P99", "最大值"} <= timing[0].keys() and len(timing) == 12


def test_an_earlier_report_is_never_overwritten(tmp_path):
    (tmp_path / "ntfs-check.jsonl").write_text("earlier")
    assert simulate(tmp_path) == 2
    assert (tmp_path / "ntfs-check.jsonl").read_text() == "earlier"


def test_reports_have_no_names_or_paths(tmp_path, monkeypatch):
    for name in ("USERNAME", "USER", "LOGNAME", "COMPUTERNAME", "HOSTNAME"):
        monkeypatch.setenv(name, "private-name")
    assert simulate(tmp_path / "private-name", "--only", "n8") == 3
    for path in (tmp_path / "private-name").iterdir():
        text = path.read_text(encoding="utf-8")
        assert "private-name" not in text and tool.platform.node() not in text


class Changed(tool.Target):
    """第二個項目開始之前，測試磁碟已經換掉。"""

    def __init__(self):
        self.left = 1

    def check(self):
        self.left -= 1
        if self.left < 0:
            raise tool.Refused("測試磁碟在途中換過，已經停止")


class Fake(tool.Checks):
    def n1(self):
        return [self._result("N1", "x", (tool.GOOD, ""))]

    def n2(self):
        raise AssertionError("目標不符時不能執行")

    n3 = n2


def test_a_changed_target_stops_every_later_item(tmp_path):
    report = tool.Report(tmp_path)
    stopped = tool.run_items(Fake(tmp_path, tool.REAL, None, Changed()), ["N1", "N2", "N3"], report)
    assert "換過" in stopped
    assert [(row["item"], row["status"]) for row in report.lines] == [("N1", tool.PASS), ("N2", tool.NOT_RUN), ("N3", tool.NOT_RUN)]
    assert report.finish({"evidence": tool.REAL, "system": "Windows"}, stopped) == 2


def test_an_error_is_a_failure_and_later_items_still_run(tmp_path):
    class Broken(Fake):
        def n1(self):
            raise OSError(5, "input/output error", "private-path")

        def n2(self):
            return [self._result("N2", "x", (tool.GOOD, ""))]

    report = tool.Report(tmp_path)
    assert tool.run_items(Broken(tmp_path, tool.SIMULATED, None), ["N1", "N2"], report) is None
    assert [row["status"] for row in report.lines] == [tool.FAIL, tool.DONE]
    assert report.finish({"evidence": tool.SIMULATED, "system": "Linux"}, None) == 1
    assert "private-path" not in (tmp_path / "ntfs-check.jsonl").read_text(encoding="utf-8")


def test_wrong_content_after_an_interruption_is_noticed(tmp_path):
    path = tmp_path / "emergency.bin"
    tool.create(path)
    assert tool.intact(path)
    assert not tool.rewrite(path, 4).errors
    assert tool.intact(path)
    content = bytearray(path.read_bytes())
    content[fmt.AREA_OFFSETS[0] + 200] ^= 1
    path.write_bytes(content)
    assert not tool.intact(path)


def test_a_valid_area_with_other_content_is_not_accepted(tmp_path):
    path = tmp_path / "emergency.bin"
    tool.create(path)
    with tool.Handle(path) as handle:
        journal = fmt.Journal(handle, tool.GENERATION, tool.STORE_ID, bytes(16))
        journal.note(tool.pending_for(journal.seq + 2), journal.seq + 1, 0)  # 格式正確，但不是這個版本應有的內容
    assert not tool.intact(path)


def test_acknowledged_writes_survive_killing_the_writer(tmp_path):
    path = tmp_path / "emergency.bin"
    tool.create(path)
    last = max(tool.kill_writer(path, 0.2) for _ in range(2))
    newest, _problems = fmt.latest_area(tool.areas_of(path.read_bytes()), tool.GENERATION)
    assert last > 2 and newest.seq >= last and tool.expected(newest)


def test_every_kill_happens_after_a_completed_write(tmp_path):
    """和電腦的速度無關：不等待就結束，也已經有一次確認完成的寫入。"""
    path = tmp_path / "emergency.bin"
    tool.create(path)
    assert all(tool.kill_writer(path, 0) > 2 for _ in range(5))


def test_a_lost_write_is_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "kill_writer", lambda _path, _delay: 9)  # 確認過第 9 版，檔案裡卻沒有
    args = tool.build_parser().parse_args(["simulate", "--report", "x", "--kills", "2"])
    row = tool.Checks(tmp_path, tool.SIMULATED, args).n6()[0]
    assert row["status"] == tool.FAIL and row["outcomes"] == {"遺失已經確認的寫入": 2}


def test_replacing_reports_what_was_written(tmp_path):
    row = tool.replacing(tmp_path / "a.json", 3, 4096).report()
    assert (row["成功"], row["寫入位元組"], row["讀回位元組"], row["同步成功"]) == (3, 12288, None, 3)
    assert tool.replacing(tmp_path / "missing" / "a.json", 2, 4096).report()["寫入位元組"] == 0


def test_percentiles():
    found = tool.percentiles([number / 1000 for number in range(1, 101)])
    assert (found["P50"], found["P95"], found["P99"], found["最大值"]) == (50, 95, 99, 100)


# ── 樣本數與狀態 ──

GOOD = (tool.GOOD, "")


@pytest.mark.parametrize("item, least", [("N2", 200), ("N5", 200), ("N6", 1000), ("N8", 1000)])
def test_formal_verification_needs_the_minimum_samples(item, least):
    assert tool.MINIMUM[item] == least
    status = [tool.conclude(GOOD, {"x": (count, tool.MINIMUM[item])}, tool.REAL)[0] for count in (least - 1, least, least + 1)]
    assert status == [tool.SHORT, tool.PASS, tool.PASS]


def test_one_short_method_makes_the_whole_item_short():
    status, detail = tool.conclude(GOOD, {"保持開啟": (200, 200), "重新開啟": (199, 200)}, tool.REAL)
    assert status == tool.SHORT and "重新開啟 199／200" in detail and "保持開啟" not in detail


def test_enough_samples_outside_windows_are_only_an_execution():
    assert tool.conclude(GOOD, {"x": (1000, 1000)}, tool.SIMULATED)[0] == tool.DONE


def test_problems_come_before_the_sample_count():
    assert tool.conclude((tool.BAD, "x"), {"x": (1, 1000)}, tool.REAL)[0] == tool.FAIL
    assert tool.conclude((tool.UNPROVED, "x"), {"x": (1000, 1000)}, tool.REAL)[0] == tool.UNSURE


@pytest.mark.parametrize("kills, status", [(999, tool.SHORT), (1000, tool.DONE), (1001, tool.DONE)])
def test_interruption_samples_at_the_limit(tmp_path, monkeypatch, kills, status):
    monkeypatch.setattr(tool, "kill_writer", lambda _path, _delay: 2)
    args = tool.build_parser().parse_args(["simulate", "--report", "x", "--kills", str(kills)])
    row = tool.Checks(tmp_path, tool.SIMULATED, args).n6()[0]
    assert row["status"] == status and row["samples"]["有效中斷"] == {"有效": kills, "最低": 1000}


@pytest.mark.parametrize("timings, status", [(2, tool.SHORT), (3, tool.DONE), (4, tool.DONE)])
def test_timing_samples_count_every_size_and_method(tmp_path, monkeypatch, timings, status):
    monkeypatch.setitem(tool.MINIMUM, "N8", 3)
    args = tool.build_parser().parse_args(["simulate", "--report", "x", "--timings", str(timings)])
    row = tool.Checks(tmp_path, tool.SIMULATED, args).n8()[0]
    assert row["status"] == status and len(row["samples"]) == 12
    assert {found["有效"] for found in row["samples"].values()} == {timings}


def test_default_counts_are_formal_and_quick_never_is():
    formal = tool.build_parser().parse_args(["simulate", "--report", "x"])
    tool.fill_counts(formal)
    assert (formal.samples, formal.kills, formal.timings) == (200, 1000, 1000)
    quick = tool.build_parser().parse_args(["simulate", "--report", "x", "--quick"])
    tool.fill_counts(quick)
    assert quick.samples < tool.MINIMUM["N2"] and quick.kills < tool.MINIMUM["N6"] and quick.timings < tool.MINIMUM["N8"]


@pytest.mark.parametrize("changed, code", [(None, 0), (tool.SHORT, 3), (tool.UNSURE, 3), (tool.NOT_RUN, 0), (tool.DONE, 0), (tool.FAIL, 1)])
def test_only_complete_results_qualify(tmp_path, changed, code):
    report = tool.Report(tmp_path)
    for item in tool.ITEMS:
        report.add(tool.result(item, "x", changed if changed and item == "N3" else tool.PASS, tool.REAL))
    report.add(tool.result("N7", "x", tool.NOT_RUN, tool.REAL))
    assert report.finish({"evidence": tool.REAL, "system": "Windows"}, None) == code
    summary = json.loads((tmp_path / "ntfs-check.json").read_text(encoding="utf-8"))
    assert summary["qualified"] is (changed is None)
    assert summary["evidence"]["Windows NTFS 實測"] == ("已執行" if changed is None else "部分執行")


def test_a_missing_item_or_an_early_stop_never_qualifies(tmp_path):
    for name, items, stopped in (("a", list(tool.ITEMS)[1:], None), ("b", list(tool.ITEMS), "停止")):
        report = tool.Report(tmp_path / name)
        for item in items:
            report.add(tool.result(item, "x", tool.PASS, tool.REAL))
        report.finish({"evidence": tool.REAL, "system": "Windows"}, stopped)
        assert json.loads((tmp_path / name / "ntfs-check.json").read_text(encoding="utf-8"))["qualified"] is False


# ── N2：磁碟真的已滿 ──

def tries(done=0, **errors):
    found = tool.Tries("x")
    found.done, found.errors = done, tool.Counter({name.replace("_", " "): count for name, count in errors.items()})
    return found


def full(**changes):
    found = {"before": tries(10), "replaced": [tries(ENOSPC=200), tries(ENOSPC=200)], "after": tries(ENOSPC=10), "later": tries(10), "free": (0, 0)}
    return tool.judge_full(**(found | changes))[0]


def test_a_full_disk_is_proved():
    assert full() == tool.GOOD


@pytest.mark.parametrize("changes", [
    {"before": tries(9, ENOSPC=1)}, {"before": tries()}, {"later": tries(9, EACCES=1)}, {"later": tries()},
    {"free": (4096, 0)}, {"free": (0, 4096)},
    {"replaced": [tries(1, ENOSPC=199), tries(ENOSPC=200)]}, {"replaced": [tries(ENOSPC=200), tries(1, ENOSPC=199)]},
    {"replaced": [tries(ENOSPC=200), tries()]}, {"after": tries(1, ENOSPC=9)}, {"after": tries()},
    {"replaced": [tries(EACCES=200), tries(EACCES=200)]}, {"replaced": [tries(ENOSPC=199, EACCES=1), tries(ENOSPC=200)]},
    {"replaced": [tries(**{"Windows_錯誤_5": 200}), tries(ENOSPC=200)]}, {"replaced": [tries(ENOSPC=200), tries(**{"Windows_錯誤_32": 200})]},
    {"after": tries(EACCES=10)},
])
def test_other_states_are_not_a_full_disk(changes):
    assert full(**changes) == tool.UNPROVED


def test_failed_or_wrong_rewrites_are_a_failure():
    assert tool.judge_rewrites([tries(200), tries(200)], True)[0] == tool.GOOD
    assert tool.judge_rewrites([tries(200), tries(199, ENOSPC=1)], True)[0] == tool.BAD
    assert tool.judge_rewrites([tries(200)], False)[0] == tool.BAD


@pytest.mark.parametrize("missing", ["written", "returned", "synced"])
def test_an_incomplete_write_is_not_a_sample(tmp_path, monkeypatch, missing):
    path = tmp_path / "emergency.bin"
    tool.create(path)
    real = fmt.Journal.note

    def note(journal, *more):
        before = getattr(journal.handle, missing)
        real(journal, *more)
        setattr(journal.handle, missing, before)

    monkeypatch.setattr(fmt.Journal, "note", note)
    found = tool.rewrite(path, 3)
    assert found.done == 0 and sum(found.errors.values()) == 3


# ── N3：占用與掃描 ──

def held(state, alive=True):
    found = tool.Held(state)
    found.alive = alive
    return found


@pytest.mark.parametrize("expected, state, alive, finding", [
    ("opened", "opened", True, tool.GOOD), ("opened", "opened", False, tool.UNPROVED), ("opened", "error 32", False, tool.UNPROVED),
    ("error 32", "error 32", False, tool.GOOD), ("error 32", "opened", True, tool.UNPROVED), ("error 32", "error 5", False, tool.UNPROVED),
    ("error 32", "", False, tool.UNPROVED),
])
def test_a_refused_holder_is_not_writing_under_occupation(expected, state, alive, finding):
    assert tool.judge_holder(expected, held(state, alive), tries(20), True)[0] == finding


def test_a_failed_write_under_occupation_is_a_failure():
    assert tool.judge_holder("opened", held("opened"), tries(19, EACCES=1), True)[0] == tool.BAD


@pytest.mark.parametrize("state, blocked, released, good, finding", [
    (held("opened"), tries(EACCES=20), tries(2), True, tool.GOOD), (held("opened"), tries(EACCES=20), tries(2), False, tool.BAD),
    (held("opened", False), tries(EACCES=20), tries(2), True, tool.UNPROVED), (held("error 32"), tries(EACCES=20), tries(2), True, tool.UNPROVED),
    (held("opened"), tries(1, EACCES=19), tries(2), True, tool.UNPROVED), (held("opened"), tries(ENOSPC=20), tries(2), True, tool.UNPROVED),
    (held("opened"), tries(EACCES=20), tries(EACCES=2), True, tool.UNPROVED),  # 放開之後還是寫不進去：是權限問題
])
def test_refused_writes_need_a_real_holder(state, blocked, released, good, finding):
    assert tool.judge_refused(state, blocked, released, good)[0] == finding


@pytest.mark.parametrize("code, during, good, finding", [
    (0, tries(20), True, tool.GOOD), (None, tries(20), True, tool.UNPROVED), (2, tries(20), True, tool.UNPROVED),
    (0, tries(0), True, tool.UNPROVED), (0, tries(19, EACCES=1), True, tool.BAD), (0, tries(20), False, tool.BAD),
])
def test_scan_results(code, during, good, finding):
    assert tool.judge_scan(code, during, good)[0] == finding


def test_only_writes_during_the_scan_are_counted():
    class Scan:
        left = 5

        def poll(self):
            self.left -= 1
            return None if self.left > 0 else 0

    assert tool.writes_while(Scan(), lambda: tries(1)).done == 2  # 第三次寫完時掃描已經結束
    Scan.left = 0
    assert tool.writes_while(Scan(), lambda: tries(1)).done == 0


# ── N5：陰影複製 ──

@pytest.mark.parametrize("kept, finding", [
    ([True, True, True], tool.GOOD), ([True, True, False], tool.UNPROVED), ([False, False, False], tool.UNPROVED),
    ([True, None, True], tool.UNPROVED), ([], tool.UNPROVED),
])
def test_the_shadow_copy_must_still_exist(kept, finding):
    assert tool.judge_shadow(kept)[0] == finding


# ── N4：另一個帳號的結果 ──

BATCH = {"token": "a" * 32, "batch": "b" * 16, "created_at": 1000.0, "instance": {"serial": 1, "file": 5, "born": 7, "rights": "x"}}


def report_of(**changes):
    return {"token": "a" * 32, "batch": "b" * 16, "role": tool.ORDINARY, "result": "denied", "started_at": 1010.0, "finished_at": 1011.0} | changes


def denied(report, now=BATCH["instance"], clock=1020.0, batch=BATCH):
    return tool.judge_denied(tool.ORDINARY, [report], batch, now, clock)[0]


def test_a_matching_denial_is_accepted():
    assert denied(report_of()) == tool.GOOD


@pytest.mark.parametrize("changes", [
    {"batch": "c" * 16}, {"batch": None}, {"token": "b" * 32}, {"started_at": 999.0}, {"finished_at": 1009.0}, {"finished_at": 1021.0}, {"started_at": None},
    {"result": "Windows 錯誤 32"}, {"result": "Windows 錯誤 2"}, {"result": None},
])
def test_evidence_from_elsewhere_is_not_accepted(changes):
    assert denied(report_of(**changes)) == tool.UNPROVED


@pytest.mark.parametrize("name, value", [("serial", 2), ("file", 6), ("born", 8), ("rights", "y")])
def test_a_recreated_file_or_changed_rights_invalidate_the_evidence(name, value):
    assert denied(report_of(), now=BATCH["instance"] | {name: value}) == tool.UNPROVED


def test_old_or_unreadable_evidence_is_not_accepted():
    assert denied(report_of(), clock=1000 + tool.EVIDENCE_HOURS * 3600 + 1) == tool.UNPROVED
    assert denied(report_of(), batch=None) == tool.UNPROVED
    assert denied(report_of(), now={}, batch=BATCH | {"instance": {}}) == tool.UNPROVED


def test_a_readable_file_is_a_failure():
    assert denied(report_of(result="readable")) == tool.BAD


def test_one_account_never_stands_for_another():
    reports = [report_of(role=role) for role in (tool.ORDINARY, tool.ADMINISTRATOR, tool.SERVICE, tool.OTHER_ROLE)]
    assert tool.judge_denied(tool.LOCAL_SERVICE, reports, BATCH, BATCH["instance"], 1020.0) is None


@pytest.mark.parametrize("user, groups, role", [
    ("S-1-5-19", ["S-1-5-32-545"], tool.LOCAL_SERVICE), ("S-1-5-21-1-2-3-1001", ["S-1-5-32-545"], tool.ORDINARY),
    ("S-1-5-21-1-2-3-500", ["S-1-5-32-544"], tool.ADMINISTRATOR), ("S-1-5-18", [], tool.ADMINISTRATOR), ("S-1-5-20", [], tool.SERVICE),
    ("S-1-5-80-1-2", [], tool.SERVICE), ("S-1-5-21-1-2-3-1002", ["S-1-5-6"], tool.SERVICE), ("S-1-5-7", [], tool.OTHER_ROLE),
])
def test_account_roles(user, groups, role):
    assert tool.role_of(user, groups) == role


class Disk:
    """只有資料夾的假測試磁碟。"""

    def __init__(self, work):
        (work / "disk").mkdir(parents=True)
        self.work, self.root, self.state, self.volume = work, work / "disk", STATE, {"serial": 1}


def test_importing_evidence_never_recreates_the_file(tmp_path, monkeypatch):
    class Acl:
        create_private_directory = staticmethod(lambda path: path.mkdir())
        problem = staticmethod(lambda path, directory: None)

    class Win:
        rights = staticmethod(lambda path: b"same")
        is_admin = staticmethod(lambda: True)

    import app
    monkeypatch.setitem(sys.modules, "app.windows_acl", Acl)
    monkeypatch.setattr(app, "windows_acl", Acl, raising=False)
    monkeypatch.setattr(tool, "win", Win, raising=False)
    disk = Disk(tmp_path)

    def run(*reports):
        args = tool.build_parser().parse_args(["simulate", "--report", "x", *(part for path in reports for part in ("--denied-report", str(path)))])
        return [row["status"] for row in tool.Checks(tmp_path, tool.REAL, args, disk).n4()]

    def save(name, **changes):
        batch = json.loads((disk.root / tool.BATCH_NAME).read_text(encoding="utf-8"))["batch"]
        now = tool.time.time()
        path = tmp_path / name
        path.write_text(json.dumps(report_of(batch=batch, started_at=now, finished_at=now) | changes), encoding="utf-8")
        return path

    early = tmp_path / "early.json"
    early.write_text(json.dumps(report_of()), encoding="utf-8")
    assert run(early) == [tool.UNSURE, tool.NOT_RUN, tool.UNSURE, tool.NOT_RUN]  # 沒有批次：不會自己建立
    assert not (disk.root / "private").exists()

    assert run() == [tool.PASS, tool.NOT_RUN, tool.NOT_RUN, tool.NOT_RUN]
    file = (disk.root / "private/emergency.bin").stat().st_ino
    service, person = save("service.json", role=tool.LOCAL_SERVICE), save("person.json")
    assert run(service, person) == [tool.PASS, tool.PASS, tool.PASS, tool.NOT_RUN]
    assert run(person) == [tool.PASS, tool.NOT_RUN, tool.PASS, tool.NOT_RUN]
    assert (disk.root / "private/emergency.bin").stat().st_ino == file
    run()  # 新的批次：先前的結果不再有效
    assert run(service, person) == [tool.PASS, tool.UNSURE, tool.UNSURE, tool.NOT_RUN]
