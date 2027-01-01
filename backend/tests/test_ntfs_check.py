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
    assert simulate(tmp_path / "report") == 0
    summary = json.loads((tmp_path / "report/ntfs-check.json").read_text(encoding="utf-8"))
    status = {name: {row["status"] for row in summary["results"] if row["item"] == name} for name in (*tool.ITEMS, "N7")}
    assert status["N6"] == status["N8"] == {tool.PASS}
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
    assert simulate(tmp_path / "private-name", "--only", "n8") == 0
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
        return [self._result("N1", "x", True)]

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
            return [self._result("N2", "x", True)]

    report = tool.Report(tmp_path)
    assert tool.run_items(Broken(tmp_path, tool.SIMULATED, None), ["N1", "N2"], report) is None
    assert [row["status"] for row in report.lines] == [tool.FAIL, tool.PASS]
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
