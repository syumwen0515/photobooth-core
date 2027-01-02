"""驗收工具的安全性：測試資料的隔離與清理、磁碟保留、報告不含機密、判定順序，以及唯讀工具真的不寫入。"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BACKEND / "tools"), str(BACKEND / "benchmarks")]
import acceptance  # noqa: E402
import acceptance_batch  # noqa: E402
import acceptance_evidence  # noqa: E402
import acceptance_files  # noqa: E402
import acceptance_host  # noqa: E402
import acceptance_rules as rules  # noqa: E402
import acceptance_summary  # noqa: E402
import bench_pickup  # noqa: E402
import bench_report  # noqa: E402
import load_plan  # noqa: E402
import load_run  # noqa: E402
from pickup_helpers import host_time, shop  # noqa: E402,F401

FAKE_TOKEN = "fake-credential-5f2c9d71"
SECRETS = {"NGROK_AUTHTOKEN": FAKE_TOKEN, "LINE_CHANNEL_SECRET": "fake-line-secret-771", "ADMIN_PASSWORD": "fake-password-4411"}


@pytest.fixture
def host(tmp_path):
    """一台主機：正式服務的資料、測試安裝、測試資料夾與報告資料夾都分開。"""
    formal = tmp_path / "service"
    for name in ("storage/incoming", "logs", ".photobooth-secrets", "backup_work"):
        (formal / name).mkdir(parents=True)
    (formal / "storage" / "accounts.json").write_text("[]")
    (formal / "storage" / "incoming" / "guest.jpg").write_bytes(b"guest")
    for name in ("temp", "report", "install/storage/incoming"):
        (tmp_path / name).mkdir(parents=True)
    found = SimpleNamespace(root=tmp_path, formal=formal / "storage", temp=tmp_path / "temp", report=tmp_path / "report", install=tmp_path / "install" / "storage")
    found.environment = os.environ | SECRETS | {
        "PB_TEST_STORAGE_DIR": str(found.formal), "LOG_DIR": str(formal / "logs"), "MFA_SECRETS_DIR": str(formal / ".photobooth-secrets"),
        "BACKUP_WORK_DIR": str(formal / "backup_work"), "PYTHONUTF8": "1"}
    return found


def _run(host, script, *arguments, code=None):
    """和正式主機相同：-I 的搜尋路徑行為和嵌入版 Python 一樣。"""
    command = [sys.executable, "-I", "-X", "utf8", *(["-c", code] if code else [str(BACKEND / script)]), *map(str, arguments)]
    return subprocess.run(command, cwd=host.root, env=host.environment, capture_output=True, text=True, encoding="utf-8", timeout=180)


def _tree(folder):
    return {str(path.relative_to(folder)): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None) for path in sorted(folder.rglob("*"))}


def _link(link: Path, target: Path) -> None:
    """Windows 用目錄連接點：不需要特別的權限，也是實際會遇到的。"""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


# ── 測試資料夾的隔離 ────────────────────────────────────────

def _unsafe_targets(host, problem):
    target = host.temp
    if problem == "storage":
        target = host.formal
    elif problem == "inside":
        (target := host.formal / "incoming" / "bench").mkdir()
    elif problem == "parent":
        target = host.formal.parent
    elif problem in ("logs", ".photobooth-secrets", "backup_work"):
        target = host.formal.parent / problem
    elif problem == "link":
        _link(target := host.root / "link", host.formal)
    elif problem == "inside-link":
        (real := host.root / "elsewhere" / "sub").mkdir(parents=True)
        _link(host.root / "link", real.parent)
        target = host.root / "link" / "sub"
    elif problem == "missing":
        target = host.root / "missing"
    elif problem == "file":
        (target := host.root / "file").write_text("x")
    elif problem == "not-empty":
        (target / "mine.txt").write_text("keep")
    elif problem == "unknown-service":  # 環境變數沒有指出的另一個服務
        (other := host.root / "other" / "storage").mkdir(parents=True)
        (other / "photo_codes.json").write_text("{}")
        (target := other / "deep" / "temp").mkdir(parents=True)
    elif problem == "copied-mark":
        (source := host.root / "marked").mkdir()
        acceptance.write_mark(source, "base", "bench")
        shutil.copy2(source / acceptance.MARK, target / acceptance.MARK)
        (target / "mine.txt").write_text("keep")
    return target


@pytest.mark.parametrize("problem", ["storage", "inside", "parent", "logs", ".photobooth-secrets", "backup_work", "link", "inside-link", "missing", "file",
                                     "not-empty", "unknown-service", "copied-mark"])
def test_unsafe_test_folders_are_refused(host, problem):
    target = _unsafe_targets(host, problem)
    before = _tree(host.root)
    done = _run(host, "tools/check_host.py", "--time-only", code="\n".join([
        "import sys", f"sys.path.insert(0, {str(BACKEND / 'tools')!r})", "import acceptance",
        f"sys.exit(acceptance.run(lambda: acceptance.Workspace({str(target)!r}, 'bench') and 0))"]))
    assert done.returncode == acceptance.UNSAFE, done.stderr
    assert _tree(host.root) == before


@pytest.mark.parametrize("script, arguments", [
    ("benchmarks/bench_pickup.py", ["--photos", "10"]), ("benchmarks/bench_pickup_sessions.py", ["--scale", "20:10:0"]),
    ("tools/make_test_photos.py", ["make", "--count", "1"]), ("tools/check_host.py", ["--probe"])])
def test_every_writing_tool_checks_the_folder(host, script, arguments):
    before = _tree(host.formal)
    extra = ["--formal-storage", host.install] if "make" in arguments else []
    option = [] if "--probe" in arguments else ["--temp"]
    done = _run(host, script, *arguments, *option, host.formal, *extra)
    assert done.returncode == acceptance.UNSAFE, done.stdout + done.stderr
    assert _tree(host.formal) == before


def test_network_paths_are_refused():
    for path in (r"\\server\share", r"\\?\C:\temp"):
        if os.name == "nt":
            with pytest.raises(acceptance.UnsafePathError):
                acceptance.real_folder(path, "測試資料夾")


def test_reports_stay_out_of_the_service_folders(host):
    done = _run(host, "tools/check_host.py", "--time-only", "--report", host.formal)
    assert done.returncode == acceptance.UNSAFE and [path.name for path in host.formal.iterdir()].count("accounts.json") == 1
    assert not list(host.formal.glob("check_host*"))


# ── 清理 ────────────────────────────────────────────────────

def _isolated(host, monkeypatch):
    monkeypatch.setattr(acceptance, "product_folders", lambda: {"storage": host.formal})


def test_cleanup_removes_only_its_own_folder_and_never_follows_links(host, monkeypatch):
    _isolated(host, monkeypatch)
    (outside := host.root / "outside").mkdir()
    (outside / "keep.txt").write_text("keep")
    with acceptance.Workspace(host.temp, "bench") as first:
        with acceptance.Workspace(host.temp, "bench") as second:
            (second.folder / "deep").mkdir()
            _link(second.folder / "link", outside)
            _link(second.folder / "deep" / "link", outside)
        assert first.folder.is_dir() and not second.folder.exists()
    assert (outside / "keep.txt").read_text() == "keep" and not list(host.temp.iterdir())


def test_interrupted_work_is_kept_and_can_be_recognised_later(host, monkeypatch, capsys):
    _isolated(host, monkeypatch)
    with pytest.raises(KeyboardInterrupt), acceptance.Workspace(host.temp, "bench") as space:
        (space.folder / "data").write_text("x")
        raise KeyboardInterrupt
    assert str(space.folder) in capsys.readouterr().err and (space.folder / "data").exists()
    (mine := host.temp / "photobooth-mine").mkdir()  # 名稱相似，但不是工具建立的
    (mine / "keep.txt").write_text("keep")
    shown = _run(host, "tools/acceptance.py", "clean", "--temp", host.temp)
    assert shown.returncode == 0 and space.folder.name in shown.stdout and mine.name not in shown.stdout and space.folder.exists()
    assert _run(host, "tools/acceptance.py", "clean", "--temp", host.temp, "--yes").returncode == 0
    assert not space.folder.exists() and (mine / "keep.txt").exists()


def test_cleanup_that_stopped_halfway_can_continue(host, monkeypatch):
    _isolated(host, monkeypatch)
    space = acceptance.Workspace(host.temp, "bench")
    for name in ("a", "b"):
        (space.folder / name).mkdir()
    remove, calls = acceptance_files.Held._remove_tree, []

    def once(held, name):
        calls.append(name)
        if len(calls) == 2:
            raise PermissionError
        remove(held, name)
    monkeypatch.setattr(acceptance_files.Held, "_remove_tree", once)
    assert acceptance.remove_work(space.folder) == ["PermissionError"]
    assert acceptance.read_mark(space.folder, "work")
    assert acceptance.remove_work(space.folder) == [] and not space.folder.exists()


@pytest.mark.parametrize("target", ["formal", "unmarked", "renamed"])
def test_cleanup_refuses_folders_it_did_not_make(host, monkeypatch, target):
    _isolated(host, monkeypatch)
    folder = host.formal
    if target != "formal":
        folder = acceptance.Workspace(host.temp, "bench").folder
        (folder / "keep.txt").write_text("keep")
        if target == "unmarked":
            (folder / acceptance.MARK).unlink()
        else:
            folder = folder.rename(host.temp / "other")
    before = _tree(folder)
    with pytest.raises(acceptance.UnsafePathError):
        acceptance.remove_work(folder)
    assert _tree(folder) == before


# ── 測試照片 ────────────────────────────────────────────────

def _photos(host, *arguments):
    return _run(host, "tools/make_test_photos.py", *arguments, "--formal-storage", host.formal)


def test_photos_only_go_into_a_marked_test_install(host):
    made = _photos(host, "make", "--temp", host.temp, "--count", 2, "--size-mb", 0.05)
    assert made.returncode == 0, made.stderr
    source, = host.temp.glob("photobooth-photos-*")

    def send(storage, *extra):
        return _photos(host, "send", "--from", source, "--storage", storage, "--interval", 0, "--seconds", 0, *extra)
    before = _tree(host.formal)
    assert send(host.install).returncode == acceptance.UNSAFE  # 還沒有標記
    assert send(host.formal).returncode == acceptance.UNSAFE
    marked = _run(host, "tools/acceptance.py", "mark-test-install", "--storage", host.install, "--formal-storage", host.formal)
    assert marked.returncode == 0, marked.stderr
    assert _run(host, "tools/acceptance.py", "mark-test-install", "--storage", host.formal, "--formal-storage", host.install).returncode == acceptance.UNSAFE
    for name in (acceptance.MARK,):  # 把標記複製到正式 storage 也不算數
        shutil.copy2(host.install / name, host.formal / name)
    assert send(host.formal).returncode == acceptance.UNSAFE
    (host.formal / acceptance.MARK).unlink()
    assert {name: value[1] for name, value in _tree(host.formal).items()} == {name: value[1] for name, value in before.items()}

    incoming = host.install / "incoming"
    assert send(host.install, "--mode", "temp-rename").returncode == 0
    assert sorted(path.name for path in incoming.iterdir()) == ["A-001.jpg", "A-002.jpg"]
    assert send(host.install).returncode == acceptance.FAILED  # 同名時不會默默覆寫
    assert send(host.install, "--mode", "same-name", "--count", 1).returncode == 0
    assert send(host.install, "--mode", "stop", "--count", 1, "--rename", "B").returncode == 0
    assert (incoming / "BA-001.jpg").stat().st_size == (source / "A-001.jpg").stat().st_size // 2
    original = (incoming / "A-001.jpg").read_bytes()
    assert send(host.install, "--mode", "overwrite", "--count", 1, "--edited-mb", 0.05).returncode == 0
    assert (incoming / "A-001.jpg").read_bytes() != original
    assert sorted(path.name for path in incoming.iterdir()) == ["A-001(1).jpg", "A-001.jpg", "A-002.jpg", "BA-001.jpg"]


def test_photo_folder_must_be_made_by_the_tool(host):
    (mine := host.root / "mine").mkdir()
    (mine / "A-001.jpg").write_bytes(b"real photo")
    _run(host, "tools/acceptance.py", "mark-test-install", "--storage", host.install, "--formal-storage", host.formal)
    done = _photos(host, "send", "--from", mine, "--storage", host.install)
    assert done.returncode == acceptance.UNSAFE and not list((host.install / "incoming").iterdir())


# ── 磁碟空間 ────────────────────────────────────────────────

def test_heavy_tools_estimate_first_and_stop_before_writing(host):
    for script, *arguments in (["benchmarks/bench_pickup.py", "--photos", 100], ["benchmarks/bench_pickup_sessions.py", "--photos", 100],
                               ["benchmarks/bench_pickup_sessions.py", "--scale", "500:200", "--profile", "peak-A3"]):
        done = _run(host, script, *arguments, "--temp", host.temp, "--dry-run")
        assert done.returncode == 0, done.stderr
        assert all(name in done.stdout for name in (
            "檔案數量", "照片內容", "授權及歷史紀錄", "最大暫存空間", "報告及原始樣本", "可用容量", "安全保留容量", "執行時間")) and not list(host.temp.iterdir())
        full = _run(host, script, *arguments, "--temp", host.temp, "--reserve-gb", 10 ** 7)
        assert full.returncode == acceptance.NO_SPACE and not list(host.temp.iterdir())


def test_low_space_during_the_run_keeps_results_and_is_not_a_pass(host):
    """略過事前檢查，模擬執行期間空間才變少。"""
    code = "\n".join(["import sys", f"sys.path[:0] = [{str(BACKEND / 'benchmarks')!r}]", "import bench_pickup_sessions as bench",
                      "sys.modules['bench_pickup_sessions'] = bench", "bench.bench_pickup.check_space = lambda *_: {}",
                      f"sys.argv = ['x', '--temp', {str(host.temp)!r}, '--scale', '20:10:0', '--photo-mb', '0.05', '--reserve-gb', '10000000', '--report', {str(host.report)!r}]",
                      "sys.exit(bench.acceptance.run(bench.main))"])
    done = _run(host, "", code=code)
    assert done.returncode == acceptance.NO_SPACE, done.stdout + done.stderr
    report, = (json.loads(path.read_text(encoding="utf-8")) for path in host.report.glob("*.json"))
    assert report["情境"][0]["中途停止"] is True and {row["判定"] for row in report["項目結果"]} <= {rules.NOT_RUN, rules.FEW}


def test_reserve_cannot_be_lowered():
    assert acceptance.reserve_bytes(100 * acceptance.GB, 0) == 5 * acceptance.GB
    assert acceptance.reserve_bytes(10 * acceptance.GB, 0) == 2 * acceptance.GB
    assert acceptance.reserve_bytes(4000 * acceptance.GB, 0) == 20 * acceptance.GB


# ── 判定 ────────────────────────────────────────────────────

P1 = {"limit_ms": 150, "statistic": "P95", "min_samples": 10}


@pytest.mark.parametrize("samples, options, status", [
    ([1] * 3, {"safety": ["X4"]}, rules.FAIL), ([], {"safety": ["X1"]}, rules.FAIL), ([1] * 3, {"errors": 1}, rules.FAIL), ([1] * 20, {"errors": 1}, rules.FAIL),
    ([], {}, rules.NOT_RUN), (None, {}, rules.NOT_RUN), ([1] * 9, {}, rules.FEW), ([999] * 9, {}, rules.FEW), ([150] * 10, {}, rules.FAIL),
    ([149] * 10, {}, rules.PASS), ([149] * 10, {"stopped": True}, rules.FEW), ([1] * 19 + [999], {}, rules.PASS), ([1] * 18 + [999] * 2, {}, rules.FAIL)])
def test_performance_is_judged_in_a_fixed_order(samples, options, status):
    assert rules.judge(P1, samples, **options).status == status


def test_items_without_a_threshold_are_only_measured():
    assert rules.judge({**P1, "limit_ms": None}, [9999] * 10).status == rules.MEASURED


def _measured(kind="A", samples=None, counts=None, safety=()):
    return bench_report.Measured("情境", kind, True, samples or {}, counts or {}, list(safety), False, [])


def test_stress_may_be_slow_but_never_unsafe():
    slow = {"照片發布": [900.0] * 300}
    assert bench_report.judge(_measured("A", slow), ["P1"])[0]["判定"] == rules.FAIL
    only_slow, = bench_report.judge(_measured("B", slow), ["P1"])
    assert only_slow["判定"] == rules.MEASURED and "需要分析" in only_slow["說明"]
    assert bench_report.judge(_measured("B", slow, safety=["X5"]), ["P1"])[0]["判定"] == rules.FAIL
    assert bench_report.judge(_measured("B", slow, {"照片發布": {"逾時": 1}}), ["P1"])[0]["判定"] == rules.FAIL
    assert bench_report.judge(_measured("B", {}, safety=["X1"]), ["P1", "P3"])[1]["判定"] == rules.FAIL  # 沒有樣本也不能隱藏


def test_results_that_are_not_a_pass_do_not_exit_with_zero():
    rows = {status: [{"判定": status}] for status in rules.RULES["statuses"]}
    assert {status for status, row in rows.items() if bench_report.exit_code([], row) == 0} == {rules.PASS, rules.MEASURED}
    assert bench_report.exit_code([], []) == acceptance.CANNOT_DECIDE


@pytest.mark.parametrize("case, executed, controlled, status", [
    ("T1", True, True, rules.PASS), ("T1", True, False, rules.FAIL), ("T1", True, None, rules.UNDECIDED), ("T1", False, True, rules.UNDECIDED),
    ("T1", None, None, rules.NOT_RUN), ("T13", True, False, rules.LIMIT), ("T13", True, True, rules.UNDECIDED), ("T14", True, False, rules.LIMIT),
    ("T15", None, None, rules.WAITING), ("D1", None, None, rules.WAITING)])
def test_known_limits_are_never_a_pass(case, executed, controlled, status):
    assert rules.judge_case(case, executed, controlled).status == status


def _report(origin, code, **changed):
    """內容完整、判定和樣本相符的報告。"""
    tool = "pickup_state" if code in rules.CASES else "bench_pickup_sessions"
    row = {"編號": code, "情境": rules.COMPARED, "判定": rules.PASS, "說明": ""}
    if code in rules.PERFORMANCE:
        data = load_plan.read()
        scale = load_plan.parse_scale(":".join(map(str, data["scales"][0])), data["history"])
        row["情境"] = load_plan.scenario_name(scale, load_plan.ALONE)
        samples = {name: [1.0] * 2000 for name in rules.PERFORMANCE[code]["alone"]}
        row["判定"] = rules.PASS if rules.PERFORMANCE[code]["limit_ms"] else rules.MEASURED
        body = {"主機": {}, "情境": [{"名稱": row["情境"], "分類": "A", "中途停止": False, "違反的安全性": [], "不屬於單一操作的錯誤": 0, "次數": {},
                                      "摘要（毫秒）": {}, "原始樣本（毫秒）": samples, "資源變化": []}], "項目結果": [dict(row) for _name in samples]}
    elif code in ("L11", "L12"):
        import bench_download
        tool, kind = "bench_download", {"次數": {"成功": 1, "預期的拒絕": 0, "非預期錯誤": 0, "逾時": 0}, "錯誤種類": {},
                                        **{name: [1.0] for name in ("每人 MB/秒", "連線毫秒", "首位元組毫秒", "完整下載毫秒")}}
        steps = [{"同時人數": 1, "秒": 1, "合計 MB/秒": 1.0, "縮圖": kind, "原圖": kind}]
        body = {"路徑": bench_download.ROUTES["ngrok"], "下載": steps, "違反的安全性": [], "項目結果": bench_download.results("ngrok", steps, None)}
    else:
        body = {"之前": {}, "之後": {}, "預期的改變": {}, "問題": [], "分項": rules.judge_case(code, True, True).rows(), "項目結果": [row]}
    header = {"資料來源": acceptance.ORIGINS[origin], "工具": tool, "工具版本": acceptance.VERSION, "Commit SHA": "0" * 40, "Commit 來源": "由操作者提供",
              "報告編號": secrets.token_hex(8), "驗收批次": "沒有", "執行裝置編號": "沒有", "受測主機編號": "沒有", "環境": {}, "程式內容雜湊": acceptance.code_digest(), "負載設定雜湊": acceptance.settings_digest(), "測試案例編號": code if code in rules.CASES else "P",
              "開始時間": "2027-01-01 00:00:00 +0800", "執行秒數": 1, "作業系統": "Windows 11", "Python": "3.14.2", "測試規模": "x",
              "負載參數": {"每張新照片 MB": 8, "測試磁碟": rules.SAME_DISK}}
    return {"標頭": header | changed, **body}


def _batch(host, role=acceptance.FORMAL_HOST, name="", shared=None):
    """這台裝置的批次資料夾；沒有 shared 的測試機與外部裝置，加入 host 的正式主機批次。"""
    folder = host.root / f"batch-{name or role}"
    if not folder.exists():
        folder.mkdir()
        if role != acceptance.FORMAL_HOST:
            shared = shared or _batch(host).about
        acceptance_batch._create(SimpleNamespace(batch=folder, formal_storage=[], new=False), role, host.formal if role == acceptance.FORMAL_HOST else None, shared)
    return acceptance_batch.Batch(folder)


def _write(host, report, batch, *, registered=True, folder=None):
    """和 Report.save 相同：先登記再寫入。回傳檔案。"""
    folder, header = folder or host.report, report["標頭"]
    body = json.dumps(report, ensure_ascii=False).encode()
    if registered:
        batch.register(header, body, acceptance_evidence.outcomes(report), acceptance_evidence.broken(report) if "情境" in report or "問題" in report or "違反的安全性" in report else ())
        if folder == host.report and batch.folder != _batch(host).folder:
            shutil.copy2(batch.folder / batch.journal, folder / batch.journal)
    path = folder / f"{header['工具']}-{header['測試案例編號']}-20270101-000000-{batch.run[:8]}-{header['報告編號']}.json"
    path.write_bytes(body)
    return path


def _official(origin, code, batch, **changed):
    about = batch.about
    return _report(origin, code, **{"驗收批次": batch.run, "執行裝置編號": batch.device, "受測主機編號": batch.host, "環境": about["環境"], **changed})


def _summary(host):
    return acceptance_summary.summarize(host.report, _batch(host))


def _used(summary):
    return {row["編號"] for item in summary.accepted for row in item.rows}


def test_simulated_and_wrong_place_reports_do_not_count(host):
    def report(_name, origin, code, **changed):
        batch = _batch(host, acceptance.FORMAL_HOST if origin == acceptance.SIMULATED else origin)
        (_write(host, _report(origin, code, **changed), batch, registered=False) if origin == acceptance.SIMULATED else _write(host, _official(origin, code, batch, **changed), batch))
    report("1.json", acceptance.SIMULATED, "T1")
    report("2.json", acceptance.TEST_MACHINE, "T2")
    report("3.json", acceptance.TEST_MACHINE, "P1")
    report("4.json", acceptance.FORMAL_HOST, "P2")
    # 外部取件在另一台裝置量測；在主機自己上面量的不算
    report("5.json", acceptance.EXTERNAL, "L11")
    report("6.json", acceptance.FORMAL_HOST, "L12")
    report("7.json", acceptance.EXTERNAL, "P3")
    # 不同的程式、負載設定或照片大小只供參考
    report("8.json", acceptance.FORMAL_HOST, "T1", 程式內容雜湊="0" * 64)
    report("9.json", acceptance.FORMAL_HOST, "P4", 負載設定雜湊="0" * 64)
    report("10.json", acceptance.FORMAL_HOST, "P5", 負載參數={"每張新照片 MB": 0.1, "測試磁碟": rules.SAME_DISK})
    report("11.json", acceptance.FORMAL_HOST, "P6", 負載參數={"每張新照片 MB": 8, "測試磁碟": "另一個磁碟區，或無法確認"})
    # 只能在測試機執行的破壞性案例，不接受正式主機的結果
    report("12.json", acceptance.FORMAL_HOST, "T3")
    report("13.json", acceptance.FORMAL_HOST, "B2")
    summary = _summary(host)
    assert _used(summary) == set(summary.rows) == {"T2", "P2", "L11", "L12"} and not summary.ready


def _only(host, report):
    for path in host.report.glob("*.json"):
        path.unlink()
    _write(host, report, _batch(host))
    return _summary(host)


def test_a_result_without_matching_evidence_is_not_collected(host):
    """報告寫「通過」不算數：樣本、必要的量測與回答要和判定相符，也要由對應的工具產生。"""
    formal = acceptance.FORMAL_HOST
    batch = _batch(host)
    assert _used(_only(host, _official(formal, "P6", batch))) == {"P6"} and _used(_only(host, _official(formal, "T1", batch))) == {"T1"}

    def changed(code, change):
        change(report := _official(formal, code, batch))
        summary = _only(host, report)
        assert report["標頭"]["報告編號"] in {item.id for item in summary.invalid}  # 無效的報告一定列出來，不能只是略過
        return _used(summary)
    samples = "原始樣本（毫秒）"
    assert not changed("P6", lambda report: report["情境"][0][samples].popitem())  # 少了一種整場停用
    assert not changed("P2", lambda report: report["情境"][0][samples].update({"單筆延長": [1.0] * 10}))  # 樣本不足
    assert not changed("P2", lambda report: report["情境"][0][samples].update({"單筆延長": [900.0] * 2000}))
    assert not changed("P2", lambda report: report["情境"][0].update({"中途停止": True}))
    assert not changed("P2", lambda report: report["情境"][0].update({"違反的安全性": ["X1"]}))
    assert not changed("P2", lambda report: report["標頭"].update({"工具": "bench_pickup"}))
    assert not changed("P2", lambda report: report["標頭"].pop("Commit SHA"))
    assert not changed("P2", lambda report: report.pop("情境"))
    assert not changed("T1", lambda report: report["問題"].append({"檢查": "照片", "規則": "X1", "照片代號": "", "說明": "x"}))
    assert not changed("T1", lambda report: report["分項"].update({"安全控制是否符合要求": "無法判定"}))
    assert not changed("T1", lambda report: report["標頭"].update({"測試案例編號": "T9"}))


def test_safety_failures_count_wherever_they_were_found(host):
    """在主機上量到應該拒絕卻可以下載：這裡不能代表外部取件，但安全性失敗不能消失。"""
    import bench_download
    report = _official(acceptance.FORMAL_HOST, "L11", _batch(host))
    report |= {"路徑": bench_download.ROUTES["local"], "違反的安全性": ["X4"], "項目結果": bench_download.results("local", report["下載"], None, 1, True)}
    summary = _only(host, report)
    assert [row["判定"] for row in summary.rows["L11"]] == [rules.FAIL] and summary.unsafe_ids() == {report["標頭"]["報告編號"]}


def test_stress_results_do_not_change_what_is_complete():
    needed = load_plan.required_scenarios()["P1"]
    done = [{"編號": "P1", "情境": name, "判定": rules.PASS} for name in needed]
    stress = {"編號": "P1", "情境": "另一種；stress-B1", "判定": rules.MEASURED}
    assert rules._performance(done, needed) == rules.PASS
    assert rules._performance([*done, stress], needed).startswith(f"{rules.PASS}（") and rules._performance([*done, stress | {"判定": rules.FEW}], needed).startswith(rules.PASS)
    assert rules._performance([*done, stress | {"判定": rules.FAIL}], needed) == rules.FAIL
    assert rules._performance([stress], needed).startswith(rules.FEW) and rules._performance([], needed) == rules.NOT_RUN


def test_load_settings_come_from_one_file(tmp_path):
    data = load_plan.read()
    assert {name: load_plan.scenario(data, f"peak-{name}").guests for name in data["guests"]} == {"A1": 5, "A2": 10, "A3": 20, "B1": 30, "B2": 50}
    assert {name: load_plan.scenario(data, name).kind for name in ("daily-A1", "peak-A3", "peak-B1", "stress-B2", "stress-A1")} == {
        "daily-A1": "A", "peak-A3": "A", "peak-B1": "B", "stress-B2": "B", "stress-A1": "B"}
    assert data["workloads"]["peak"]["operation_seconds"] == 10
    scales = {tuple(pair) for pair in data["scales"]}
    assert {(total, 200) for total in (200, 500, 1000, 5000, 20000)} | {(20000, 20000)} <= scales
    data["workloads"]["peak"]["photo_seconds"] = -1
    (path := tmp_path / "profiles.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_plan.read(path)


def test_planned_runs_are_long_enough_for_the_samples():
    """設定檔的時間夠不夠，照各操作的間隔就算得出來；改了間隔卻沒有改時間時在這裡失敗。"""
    for _scale, case in load_plan.planned_runs(load_plan.read()):
        load = case.load
        for code, per_minute in {"P2": 60 / load["single_seconds"], "P11": 60 / load["line_seconds"], "P10": case.guests * 60 / (load["think_seconds"] + 1)}.items():
            assert load["seconds"] / 60 * per_minute >= rules.PERFORMANCE[code]["min_samples"], (case.name, code)
        if case.kind == "A" and load["operations"]:
            assert load["seconds"] / max(load["operation_seconds"], 0.1) / len(load["operations"]) >= rules.PERFORMANCE["P3"]["min_samples"]


# ── 負載 ────────────────────────────────────────────────────

STRESS = ("--scale", "60:20:50", "--profile", "stress-B1", "--photo-mb", 0.05)
WHOLE = ("場次切換", "整場延長", "整場縮短", "整場停用")
ONE_ROUND = """
import asyncio, sys, time
sys.path[:0] = [{folder!r}]
import bench_pickup_sessions, load_run
real, slower, others = load_run.Load._operations, {slower!r}, ("取件縮圖", "取件原圖", "LINE 查詢", "照片發布", "單筆延長")

def slow(call):
    return lambda *arguments: (time.sleep(slower), call(*arguments))[1]

def finished(counts):
    done = lambda kind, times=1: counts.get(kind, dict()).get(load_run.OK, 0) >= times
    return (done("場次切換", 2) and all(map(done, {whole!r} + others))  # 第二輪開始，代表第一輪的每一步都做完
            and counts.get("停用或過期中的取件", dict()).get(load_run.REFUSED, 0) > 0)

async def one_round(self):
    turning = asyncio.ensure_future(real(self))
    try:
        while not finished(self.counter.counts) and not turning.done():
            await asyncio.sleep(0.02)
    finally:
        turning.cancel()
        result, = await asyncio.gather(turning, return_exceptions=True)
        if isinstance(result, Exception):
            raise result

load_run.Load._operations = one_round
for name in ("_create", "_change", "_revoke"):
    setattr(load_run.Load, name, slow(getattr(load_run.Load, name)))
bench_pickup_sessions.__file__ = __file__
sys.exit(load_run.acceptance.run(bench_pickup_sessions.main))
"""


@pytest.mark.parametrize("slower", [0, 1.2])
def test_load_run_counts_every_result_and_checks_safety(host, slower):
    """每一種操作都完成才結束，不靠固定時間，主機慢也會輪到每一種；最多 120 秒。slower：每次整場操作多花的秒數。"""
    (script := host.root / "one_round.py").write_text(ONE_ROUND.format(folder=str(BACKEND / "benchmarks"), slower=slower, whole=WHOLE), encoding="utf-8")
    done = _run(host, script, "--temp", host.temp, *STRESS, "--load-seconds", 120, "--report", host.report)
    assert done.returncode == acceptance.CANNOT_DECIDE, done.stdout + done.stderr  # 樣本不足不是通過
    report, = (json.loads(path.read_text(encoding="utf-8")) for path in host.report.glob("*.json"))
    found, = report["情境"]
    assert found["分類"] == "B" and not found["違反的安全性"]
    assert {"取件縮圖", "取件原圖", "LINE 查詢", "照片發布", "單筆延長", *WHOLE} <= found["次數"].keys()
    assert all(found["次數"][kind]["成功"] > 0 for kind in WHOLE)
    assert sum(count["非預期錯誤"] + count["逾時"] for count in found["次數"].values()) == 0
    assert found["次數"]["停用或過期中的取件"]["預期的拒絕"] > 0
    assert len(found["資源變化"]) >= 2 and "磁碟寫入毫秒" in found["資源變化"][0]
    assert report["標頭"]["負載參數"]["同時取件人數"] == 30 and report["標頭"]["資料來源"] == acceptance.ORIGINS["simulated"]
    assert not list(host.temp.iterdir())


def test_load_run_ends_after_the_given_time(host):
    """固定時間的負載：時間到就結束並核對資料。輪到哪些操作要看主機速度，這裡不檢查。"""
    done = _run(host, "benchmarks/bench_pickup_sessions.py", "--temp", host.temp, *STRESS, "--load-seconds", 2, "--report", host.report)
    assert done.returncode == acceptance.CANNOT_DECIDE, done.stdout + done.stderr
    report, = (json.loads(path.read_text(encoding="utf-8")) for path in host.report.glob("*.json"))
    found, = report["情境"]
    assert not found["違反的安全性"] and report["標頭"]["負載參數"]["執行秒數"] == 2
    assert sum(count["非預期錯誤"] + count["逾時"] for count in found["次數"].values()) == 0
    assert not list(host.temp.iterdir())


def test_access_that_survives_revoking_is_a_safety_failure():
    load = SimpleNamespace(access=SimpleNamespace(locate=lambda code: code == "B"), same={"A": 1, "B": 2}, ended=0)
    with pytest.raises(bench_pickup.SafetyFailure, match="X4"):
        load_run.Load._require_ended(load)


def test_unsafe_measurement_keeps_the_evidence(host):
    code = "\n".join(["import sys", f"sys.path[:0] = [{str(BACKEND / 'benchmarks')!r}]", "import json, os, pathlib, bench_pickup as bench",
                      "if '--child' in sys.argv:", "    def measure(args, results):", "        results['新照片發布'] = [1.0]", "        raise bench.SafetyFailure('X4')",
                      "    bench.measure = measure",
                      "sys.exit(bench.acceptance.run(bench.main))"])
    (script := host.root / "broken.py").write_text(code, encoding="utf-8")
    driver = f"import sys; sys.path[:0] = [{str(BACKEND / 'benchmarks')!r}]; import bench_pickup as b; real = b.run_isolated; " \
             f"b.run_isolated = lambda args, count, _script, names, extra: real(args, count, {str(script)!r}, names, extra); " \
             f"sys.argv = ['x', '--temp', {str(host.temp)!r}, '--photos', '10', '--photo-mb', '0.01']; sys.exit(b.acceptance.run(b.main))"
    done = _run(host, "", code=driver)
    assert done.returncode == acceptance.FAILED and "X4" in done.stderr
    kept, = host.temp.glob("photobooth-bench-*")
    assert json.loads((kept / "result.json").read_text(encoding="utf-8"))["原始樣本"] == {"新照片發布": [1.0]}


def test_only_the_named_baseline_version_is_accepted(host):
    done = _run(host, "benchmarks/bench_pickup.py", "--temp", host.temp, "--photos", 10, "--baseline-source", BACKEND, "--report", host.report)
    assert done.returncode == acceptance.FAILED and "不是基準版本" in done.stderr and not list(host.temp.iterdir())


# ── 報告 ────────────────────────────────────────────────────

LEAKS = [
    "https://photos.example.com/download/ABCDEF", "www.example.com", "192.168.1.20", "00:1A:2B:3C:4D:5E", "guest@example.com", r"C:\photobooth\storage", "/srv/photobooth/storage",
    "1767200000000_IMG_0001.jpg", "password=hunter2", "otpauth totp", "Bearer abc", "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA",
]


@pytest.mark.parametrize("text", LEAKS)
def test_reports_refuse_secrets_and_identities(host, monkeypatch, text):
    monkeypatch.setattr(acceptance, "product_folders", lambda: {})
    report = acceptance.Report("check_host", SimpleNamespace(origin="simulated", case="E1", commit=None), "一次")
    for content, lines in (({"說明": text}, []), ({}, [f"說明：{text}"])):
        with pytest.raises(acceptance.ReportError) as error:
            report.save(host.report, content, {"說明": acceptance.Text()}, lines)
        assert text not in str(error.value)
    assert not list(host.report.iterdir())


@pytest.mark.parametrize("content, schema", [({"其他": 1}, {"說明": acceptance.number}), ({"說明": "1"}, {"說明": acceptance.number}), ({"說明": float("nan")}, {"說明": acceptance.number})])
def test_reports_only_contain_listed_fields(host, monkeypatch, content, schema):
    monkeypatch.setattr(acceptance, "product_folders", lambda: {})
    report = acceptance.Report("check_host", SimpleNamespace(origin="simulated", case="E1", commit=None), "一次")
    with pytest.raises(acceptance.ReportError):
        report.save(host.report, content, schema, [])
    assert not list(host.report.iterdir())


def test_known_codes_credentials_and_host_names_are_found(monkeypatch):
    monkeypatch.setattr(acceptance, "_dropped", {"short-secret"})
    monkeypatch.setattr(acceptance.socket, "gethostname", lambda: "booth-pc-7.local")
    monkeypatch.setattr(acceptance.getpass, "getuser", lambda: "fred")
    assert acceptance.leak_in("取件碼 ABCDEF", {"ABCDEF"}) == "取件碼"
    assert acceptance.leak_in("x short-secret x") == "環境變數的憑證" and acceptance.leak_in(FAKE_TOKEN) == "憑證"
    assert acceptance.leak_in("在 booth-pc-7 執行") and acceptance.leak_in("帳號 FRED") and acceptance.leak_in("一般的文字 ABCDEF") is None


def test_credentials_do_not_reach_the_tools_or_their_children(host):
    code = "\n".join(["import sys, os, subprocess", f"sys.path[:0] = [{str(BACKEND / 'tools')!r}]", "import acceptance", "def main():",
                      "    print(sorted(os.environ))", "    return subprocess.run([sys.executable, '-c', 'import os; print(sorted(os.environ))']).returncode",
                      "sys.exit(acceptance.run(main))"])
    done = _run(host, "", code=code)
    assert done.returncode == 0 and not [name for name in SECRETS if name in done.stdout] and "PB_TEST_STORAGE_DIR" in done.stdout


def _everything(host, done):
    return done.stdout + done.stderr + "".join(path.read_text(encoding="utf-8") for path in host.report.iterdir())


def test_reports_of_real_runs_hold_no_secrets(host):
    runs = [_run(host, "tools/check_host.py", "--report", host.report),
            _run(host, "benchmarks/bench_pickup_sessions.py", "--temp", host.temp, "--scale", "20:10:0", "--rounds", 2, "--sessions", 1, "--heavy", 1, "--lookups", 2,
                 "--photo-mb", 0.05, "--report", host.report)]
    assert len(list(host.report.glob("*.json"))) == 2, runs[0].stderr + runs[1].stderr
    for done in runs:
        text = _everything(host, done)
        assert not [value for value in SECRETS.values() if value in text]
    for path in host.report.iterdir():
        text = path.read_text(encoding="utf-8")
        assert str(host.root) not in text and "guest.jpg" not in text
    for path in host.report.glob("*.json"):
        header = json.loads(path.read_text(encoding="utf-8"))["標頭"]
        assert {"Commit SHA", "工具版本", "測試案例編號", "開始時間", "作業系統", "Python", "測試規模", "負載參數", "資料來源"} <= header.keys()
    for path in host.report.glob("*.txt"):
        assert path.read_text(encoding="utf-8").startswith("【模擬資料，不是正式主機的驗收結果】")


# ── 環境檢查 ────────────────────────────────────────────────

def test_host_check_changes_nothing(host):
    before, code = _tree(host.formal.parent), {path for path in BACKEND.rglob("__pycache__")}
    done = _run(host, "tools/check_host.py")
    assert done.returncode in (acceptance.FAILED, acceptance.CANNOT_DECIDE), done.stderr
    assert all(f" E{number} " in done.stdout for number in range(1, 9))
    assert _tree(host.formal.parent) == before and {path for path in BACKEND.rglob("__pycache__")} == code


def test_probe_writes_only_in_its_own_folder(host):
    before = _tree(host.formal.parent)
    done = _run(host, "tools/check_host.py", "--probe", host.temp)
    assert "檔案鎖：第二個程序拿不到鎖" in done.stdout and "替換 20 次" in done.stdout, done.stdout + done.stderr
    assert _tree(host.formal.parent) == before and not list(host.temp.iterdir())


@pytest.mark.parametrize("model, generation", [
    ("12th Gen Intel(R) Core(TM) i5-12400", 12), ("Intel(R) Core(TM) i7-8700 CPU @ 3.20GHz", 8), ("Intel(R) Core(TM) i5-13600K", 13), ("13th Gen Intel(R) Core(TM) i7-1355U", 13),
    ("Intel(R) Core(TM) i7-1065G7 CPU", 10), ("Intel(R) Core(TM) Ultra 7 155H", 15), ("AMD Ryzen 7 5800X", None), ("Intel(R) N100", None)])
def test_processor_generation(model, generation):
    assert acceptance_host.intel_generation(model) == generation


def test_resources_can_be_read_on_this_machine(tmp_path):
    memory = acceptance_host.memory()
    assert memory["實體記憶體 MB"] > memory["可用記憶體 MB"] > 0 and acceptance_host.process_memory() > 1
    assert "分頁檔使用 MB" in acceptance_host.page_file() and acceptance_host.cpu_model()
    assert all(acceptance_host.volume(tmp_path)) and Path(acceptance_host.process_image(os.getpid())).exists()
    writes, reads = acceptance_host.disk_latency(tmp_path, 3)
    assert len(writes) == len(reads) == 3 and not list(tmp_path.iterdir())


# ── 下載量測 ────────────────────────────────────────────────

@pytest.fixture
def web():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            photo = "GQQDAA" in self.path
            body = b"x" * 5000
            self.send_response(404 if "GXNEAA" in self.path else 200)
            self.send_header("Content-Type", "image/jpeg" if photo else "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/download/"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("code, extra, exit_code, counted", [("GQQDAA", [], 0, "成功"), ("HTMLAA", [], 1, "非預期錯誤"), ("GXNEAA", [], 1, "非預期錯誤"),
                                                             ("GXNEAA", ["--refused-expected"], 0, "預期的拒絕")])
def test_downloads_are_counted_without_revealing_the_link(host, web, code, extra, exit_code, counted):
    (links := host.root / "links.txt").write_text(web + code)
    done = _run(host, "benchmarks/bench_download.py", "--links", links, "--route", "ngrok", "--approved-test-tunnel", "--people", 1, 5, "--rounds", 4,
                "--report", host.report, *extra)
    assert done.returncode == exit_code, done.stdout + done.stderr
    report, = (json.loads(path.read_text(encoding="utf-8")) for path in host.report.glob("*.json"))
    assert [step["原圖"]["次數"][counted] for step in report["下載"]] == [4, 4]
    assert code not in _everything(host, done) and "127.0.0.1" not in _everything(host, done)


def test_external_downloads_need_confirmation_and_local_ones_do_not_count(host, web):
    (links := host.root / "links.txt").write_text(web + "GQQDAA")
    assert _run(host, "benchmarks/bench_download.py", "--links", links, "--route", "ngrok").returncode == 2
    done = _run(host, "benchmarks/bench_download.py", "--links", links, "--route", "local", "--people", 1, "--rounds", 1, "--report", host.report)
    assert done.returncode == 0, done.stderr
    assert json.loads(next(host.report.glob("*.json")).read_text(encoding="utf-8"))["項目結果"] == []
    links.write_text("not a link SECRET")
    wrong = _run(host, "benchmarks/bench_download.py", "--links", links, "--route", "local")
    assert wrong.returncode == acceptance.FAILED and "SECRET" not in wrong.stderr


# ── 文件 ────────────────────────────────────────────────────

def test_manual_shows_the_same_rules_as_the_tools():
    manual = (BACKEND.parent / "docs" / "acceptance.md").read_text(encoding="utf-8")
    table = manual.split("<!-- 以下由 tools/acceptance.py matrix 產生 -->\n")[1].split("<!-- 以上由程式產生 -->")[0]
    assert table.strip() == rules.markdown().strip(), "請重新執行 tools/acceptance.py matrix，並更新 docs/acceptance.md"


def test_ci_uses_the_same_baseline_version():
    workflow = (BACKEND.parent / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert f"BASELINE: {rules.RULES['baseline']['commit']}" in workflow


def test_tools_contain_no_destructive_commands():
    """自動斷電、寫滿磁碟、修改主機時間與上傳報告都不在工具裡。"""
    names = ["tools/acceptance.py", "tools/acceptance_host.py", "tools/acceptance_rules.py", "tools/acceptance_batch.py", "tools/acceptance_summary.py", "tools/acceptance_run.py", "tools/check_host.py", "tools/pickup_state.py", "tools/make_test_photos.py",
             *(f"benchmarks/{path.name}" for path in (BACKEND / "benchmarks").glob("*.py"))]
    for name in names:
        code = (BACKEND / name).read_text(encoding="utf-8")
        for word in ("shutdown /", "Set-Date", "SetSystemTime", "clock_settime", "ExitWindowsEx", "diskpart", "fsutil", "w32tm /resync", "requests.post", "urlopen", "\"POST\""):
            assert word not in code, (name, word)


# ── 確認之後才被調換 ────────────────────────────────────────

def _swapped(path: Path, victim: Path) -> bool:
    """把 path 換成 victim 的內容（連結）；Windows 拿住期間不能改名，所以調換會失敗。"""
    try:
        path.rename(path.with_name(f"{path.name}-moved"))
    except OSError:
        assert os.name == "nt"
        return False
    _link(path, victim)
    return True


@pytest.mark.parametrize("moment", ["before-check", "before-delete"])
@pytest.mark.parametrize("level", ["work", "base", "above"])
def test_cleanup_never_deletes_what_was_swapped_in(host, monkeypatch, moment, level):
    _isolated(host, monkeypatch)
    (base := host.root / "above" / "base").mkdir(parents=True)
    folder = acceptance.Workspace(base, "bench").folder
    (folder / "data").write_text("x")
    # 正式資料剛好有相同的名稱：只看路徑的清理會刪掉它
    victim = host.root / "victim" / {"work": "", "base": folder.name, "above": f"base/{folder.name}"}[level]
    victim.mkdir(parents=True)
    (victim / "data").write_text("formal")
    target = {"work": folder, "base": base, "above": base.parent}[level]
    done = []

    def swap_first(real):
        def call(*args, **options):
            if not done:
                done.append(_swapped(target, host.root / "victim"))
            return real(*args, **options)
        return call
    if moment == "before-check":
        monkeypatch.setattr(acceptance, "require_separate", swap_first(acceptance.require_separate))
    else:
        monkeypatch.setattr(acceptance_files.Held, "empty", swap_first(acceptance_files.Held.empty))
    try:
        acceptance.remove_work(folder)
    except acceptance.UnsafePathError:
        pass
    else:
        assert not done[0] or level != "work"
    assert done and (victim / "data").read_text() == "formal"


def _test_photos(host):
    _run(host, "tools/acceptance.py", "mark-test-install", "--storage", host.install, "--formal-storage", host.formal)
    _photos(host, "make", "--temp", host.temp, "--count", 1, "--size-mb", 0.05)
    source, = host.temp.glob("photobooth-photos-*")
    return source


def _send(host, source, *extra):
    return _photos(host, "send", "--from", source, "--storage", host.install, "--interval", 0, "--seconds", 0, *extra)


@pytest.mark.parametrize("names", [["../../service/storage/incoming/guest"], ["A-001", "A-001"], ["/etc/x-001"], ["guest"], ["A-001.jpg"], "A-001", [1], []])
def test_changed_photo_list_is_refused(host, names):
    source = _test_photos(host)
    (source / "manifest.json").write_text(json.dumps({"names": names}))
    before = _tree(host.formal)
    assert _send(host, source).returncode == acceptance.UNSAFE
    assert not list((host.install / "incoming").iterdir()) and _tree(host.formal) == before


@pytest.mark.parametrize("problem", ["hard-link", "link", "other-tool"])
def test_only_photos_made_by_the_tool_are_sent(host, problem):
    source, guest = _test_photos(host), host.formal / "incoming" / "guest.jpg"
    if problem == "other-tool":
        mark = json.loads((source / acceptance.MARK).read_text(encoding="utf-8"))
        (source / acceptance.MARK).write_text(json.dumps(mark | {"tool": "bench"}), encoding="utf-8")
    else:
        (source / "A-001.jpg").unlink()
        if problem == "link" and os.name == "nt":
            pytest.skip("建立檔案的符號連結需要特別的權限")
        os.link(guest, source / "A-001.jpg") if problem == "hard-link" else (source / "A-001.jpg").symlink_to(guest)
    assert _send(host, source).returncode == acceptance.UNSAFE and not list((host.install / "incoming").iterdir())


@pytest.mark.parametrize("kind", ["hard-link", "link", "folder"])
def test_overwrite_never_reaches_another_file(host, kind):
    source, guest, target = _test_photos(host), host.formal / "incoming" / "guest.jpg", host.install / "incoming" / "A-001.jpg"
    if kind == "link" and os.name == "nt":
        pytest.skip("建立檔案的符號連結需要特別的權限")
    os.link(guest, target) if kind == "hard-link" else target.symlink_to(guest) if kind == "link" else target.mkdir()
    done = _send(host, source, "--mode", "overwrite", "--edited-mb", 0.05)
    assert done.returncode != 0 and guest.read_bytes() == b"guest", done.stdout


def test_restart_stops_when_the_file_was_replaced(host, monkeypatch):
    import make_test_photos
    guest, incoming = host.formal / "incoming" / "guest.jpg", host.install / "incoming"

    def replace(seconds):
        if seconds == 5:  # 停止的那 5 秒
            (incoming / "A-001.jpg").unlink()
            (incoming / "A-001.jpg").write_bytes(guest.read_bytes())
    monkeypatch.setattr(make_test_photos.time, "sleep", replace)
    with acceptance_files.Held(incoming) as held:
        sender = make_test_photos.Sender(held, acceptance.DiskWatch(incoming, 0))
        with pytest.raises(acceptance.UnsafePathError):
            sender.send("A-001.jpg", b"x" * 100, "restart", 0)
    assert (incoming / "A-001.jpg").read_bytes() == b"guest"


def test_low_space_stops_sending_before_the_next_photo(host, monkeypatch):
    import make_test_photos
    incoming, free = host.install / "incoming", [1000]
    monkeypatch.setattr(acceptance.shutil, "disk_usage", lambda _folder: SimpleNamespace(total=10_000, free=free[0]))
    with acceptance_files.Held(incoming) as held:
        sender = make_test_photos.Sender(held, acceptance.DiskWatch(incoming, 500))
        sender.send("A-001.jpg", b"x" * 400, "normal", 0)
        with pytest.raises(acceptance.LowSpaceError):
            sender.send("A-001.jpg", b"y" * 600, "overwrite", 0)  # 目前還夠，寫入之後就不夠
    assert (incoming / "A-001.jpg").read_bytes() == b"x" * 400


def test_reversed_arguments_do_not_mark_the_formal_service(host):
    def mark(storage, formal):
        return _run(host, "tools/acceptance.py", "mark-test-install", "--storage", storage, "--formal-storage", formal).returncode
    for path in (host.formal / "incoming").iterdir():
        path.unlink()  # 正式服務還沒有照片
    before = _tree(host.formal)
    assert mark(host.formal, host.install) == acceptance.UNSAFE and _tree(host.formal) == before
    (empty := host.root / "empty" / "storage").mkdir(parents=True)
    assert mark(host.install, empty) == acceptance.UNSAFE  # 看不出哪一個才是正式的
    (trace := host.install.parent / ".photobooth-secrets").mkdir()
    assert mark(host.install, host.formal) == acceptance.UNSAFE  # 啟動過的安裝
    trace.rmdir()
    assert mark(host.install, host.formal) == 0


# ── 量測程序自己的檢查 ──────────────────────────────────────

@pytest.mark.parametrize("script, extra", [("bench_pickup.py", []), ("bench_pickup_sessions.py", ["--alone"]), ("bench_pickup_sessions.py", ["--scale=20:10:0", "--profile=daily-A1"])])
@pytest.mark.parametrize("folders", ["formal", "none", "partly", "unmarked"])
def test_child_process_checks_its_folders_itself(host, monkeypatch, script, extra, folders):
    _isolated(host, monkeypatch)
    work = acceptance.Workspace(host.temp, "bench").folder
    mine = {name: str(work / part) for name, part in bench_pickup.SETTINGS.items()}
    if folders == "none":
        host.environment = {name: value for name, value in host.environment.items() if name not in mine}
    elif folders == "partly":  # storage 正確，但受保護資料夾是正式的
        host.environment |= mine | {"MFA_SECRETS_DIR": str(host.formal.parent / ".photobooth-secrets")}
    elif folders == "unmarked":
        (work / acceptance.MARK).unlink()
        host.environment |= mine
    before = _tree(host.root), _tree(BACKEND / "storage")
    done = _run(host, f"benchmarks/{script}", "--child", "--photos=10", "--history=0", "--rounds=2", "--lookups=2", "--photo-mb=0.01", *extra)
    assert done.returncode == acceptance.UNSAFE, done.stdout + done.stderr
    assert (_tree(host.root), _tree(BACKEND / "storage")) == before


def test_baseline_step_alone_does_not_touch_the_service(host):
    before = _tree(host.formal.parent)
    done = _run(host, "benchmarks/baseline_start.py", BACKEND)
    assert done.returncode == acceptance.UNSAFE and _tree(host.formal.parent) == before, done.stderr


def test_full_results_cannot_be_written_into_the_service(host):
    def measure(target):
        return _run(host, "benchmarks/bench_pickup.py", "--temp", host.temp, "--photos", 10, "--json", target).returncode
    before = _tree(host.formal)
    assert measure(host.formal / "result.json") == acceptance.UNSAFE and _tree(host.formal) == before
    assert measure(host.report / "result.txt") == acceptance.UNSAFE
    (host.report / "old.json").write_text("keep")
    assert measure(host.report / "old.json") == 2 and (host.report / "old.json").read_text() == "keep"


@pytest.mark.parametrize("text", LEAKS)
def test_full_results_are_checked_like_reports(host, monkeypatch, text):
    monkeypatch.setattr(acceptance, "product_folders", lambda: {})
    for content in ({"結果": [{"錯誤": [text]}]}, {text: 1}):
        with pytest.raises(acceptance.ReportError):
            acceptance.save_raw(host.report / "result.json", content)
    assert not list(host.report.iterdir())


@pytest.mark.parametrize("case", ["E0-guest.jpg", "guest", "P1-../x", "T1-", "ABCDEF", "Z9"])
def test_case_numbers_cannot_carry_other_text(host, case):
    done = _run(host, "tools/check_host.py", "--time-only", "--report", host.report, "--case", case)
    assert done.returncode == 2 and not list(host.report.iterdir())
    assert not acceptance.is_case(case) and acceptance.is_case("T1-2") and acceptance.is_case("P13")


def test_output_is_utf8_without_the_environment_setting(host):
    """嵌入版 Python 不看 PYTHONUTF8；輸出到檔案時 Windows 會改用系統的編碼。"""
    done = subprocess.run([sys.executable, "-I", "-X", "utf8=0", str(BACKEND / "tools" / "check_host.py"), "--time-only"], cwd=host.root,
                          env=host.environment | {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"}, capture_output=True, timeout=60)
    assert "時區" in done.stdout.decode("utf-8")


# ── 不會錯誤通過 ────────────────────────────────────────────

def test_errors_outside_the_listed_items_fail_the_whole_scenario():
    good = {"照片發布": [1.0] * 300}
    bad = {"停用或過期中的取件": {"非預期錯誤": 1, "逾時": 0}}
    assert {row["判定"] for row in bench_report.judge(_measured("A", good, bad), ["P1", "P3"])} == {rules.FAIL}


def test_every_planned_operation_needs_a_result():
    case = load_plan.scenario(load_plan.read(), "stress-B1")
    measured = _measured("B", {"照片發布": [1.0] * 300})._replace(required=load_plan.operations_of(case))
    rows = bench_report.judge(measured, [code for code in rules.PERFORMANCE if code != "P13"])
    assert {row["編號"] for row in rows if row["判定"] == rules.NOT_RUN} == {"P2", "P3", "P4", "P5", "P6", "P7", "P9", "P10", "P11", "P12"}
    assert bench_report.exit_code([measured], rows) == acceptance.CANNOT_DECIDE
    assert any("停用或過期中的取件" in row["說明"] for row in rows)


def test_restart_reports_have_the_names_the_matrix_needs():
    data = load_plan.read()
    result = {"原始樣本": {"啟動額外耗時": [1.0] * 20}}
    made = {bench_report.alone(load_plan.start_scale(count, data["history"]), result).name for count in data["start_photos"]}
    assert made == {step.scenario for step in load_plan.steps(load_plan.read()) if step.codes == ("P13",)} > set(load_plan.required_scenarios()["P13"])


def test_low_space_from_the_start_stops_the_preparation(host):
    """準備資料之前就不足：不建立照片，也不繼續下一種張數。"""
    code = "\n".join(["import sys", f"sys.path[:0] = [{str(BACKEND / 'benchmarks')!r}]", "import bench_pickup as bench", "bench.check_space = lambda *_: {}",
                      "calls, real = [], bench.run_isolated", "def once(*args, **options):", "    calls.append(1)", "    return real(*args, **options)", "bench.run_isolated = once",
                      f"sys.argv = ['x', '--temp', {str(host.temp)!r}, '--photos', '10', '20', '--reserve-gb', '10000000']",
                      "code = bench.acceptance.run(bench.main)", "print('calls', len(calls))", "sys.exit(code)"])
    done = _run(host, "", code=code)
    assert done.returncode == acceptance.NO_SPACE and "calls 1" in done.stdout, done.stdout + done.stderr


def test_one_photo_in_a_session_is_refused_before_measuring(host):
    done = _run(host, "benchmarks/bench_pickup_sessions.py", "--temp", host.temp, "--scale", "200:1")
    assert done.returncode == 2 and "至少要有 2 張" in done.stderr


def test_refused_codes_that_still_download_are_a_safety_failure(host, web):
    (links := host.root / "links.txt").write_text(web + "GQQDAA")
    for route in ("local", "ngrok"):
        done = _run(host, "benchmarks/bench_download.py", "--links", links, "--route", route, "--approved-test-tunnel", "--people", 1, "--rounds", 2, "--refused-expected",
                    "--report", host.report)
        assert done.returncode == acceptance.FAILED, done.stdout + done.stderr
    for path in host.report.glob("*.json"):
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["違反的安全性"] == ["X4"] and [row["判定"] for row in report["項目結果"]] == [rules.FAIL]


def test_external_downloads_are_not_measured_on_the_host(host, web):
    (links := host.root / "links.txt").write_text(web + "GQQDAA")
    external = ("benchmarks/bench_download.py", "--links", links, "--route", "ngrok", "--approved-test-tunnel", "--people", 1, "--rounds", 2, "--report", host.report)
    assert _run(host, *external, "--origin", "formal-host").returncode == 2
    done = _run(host, *external, "--origin", "external-client")
    assert done.returncode == acceptance.FAILED and "--batch" in done.stderr and not list(host.report.iterdir())  # 沒有批次就分不出是量測哪一台主機
    device = _batch(host, acceptance.EXTERNAL)
    done = _run(host, *external, "--origin", "external-client", "--batch", device.folder)
    assert done.returncode == 0, done.stdout + done.stderr
    shutil.copy2(device.folder / device.journal, host.report)
    assert set(_summary(host).rows) == {"L11", "L12"}


# ── 檢查之後才調換 ──────────────────────────────────────────

def _ground(host, monkeypatch):
    _isolated(host, monkeypatch)
    root = acceptance.Workspace(host.temp, "bench").folder
    for name in ("storage/incoming", "private"):
        (root / name).mkdir(parents=True)
    return root, acceptance.Ground(root, root / "storage", root / "storage" / "incoming", [root / "private"])


@pytest.mark.parametrize("name", ["storage", "storage/incoming", "private"])
def test_measurement_stops_when_its_folders_are_swapped(host, monkeypatch, name):
    """隔離檢查通過之後才把資料夾換成連到別處的連結：下一次寫入之前就要停止。"""
    root, ground = _ground(host, monkeypatch)
    monkeypatch.setattr(bench_pickup, "ground", ground)
    (victim := host.root / "victim" / "incoming").mkdir(parents=True)
    try:
        ground.check()
        if _swapped(root / name, victim):
            with pytest.raises(acceptance.UnsafePathError):
                bench_pickup.put_photo("a.jpg", b"x")
            with pytest.raises(acceptance.UnsafePathError):
                bench_pickup.put_codes(SimpleNamespace(PHOTO_CODES_FILE=Path("photo_codes.json")), "{}")
        else:
            bench_pickup.put_photo("a.jpg", b"x")
    finally:
        ground.close()
    assert not list(victim.iterdir())


def test_swapped_folders_stop_the_load_run_with_the_unsafe_exit_code(monkeypatch):
    class Load:
        def __init__(self, *_arguments):
            pass

        async def execute(self, _seconds):
            raise acceptance.UnsafePathError("x")
    monkeypatch.setattr(load_run, "Load", Load)
    monkeypatch.setattr(load_run.logging, "disable", lambda _level: None)  # 不影響之後的測試
    with pytest.raises(acceptance.UnsafePathError):
        load_run.measure(SimpleNamespace(profiles=None, profile="daily-A1", scale="20:10", load_seconds=1), {})


@pytest.mark.parametrize("name", ["storage", "storage/incoming", "private", "logs"])
def test_baseline_refuses_a_marked_folder_with_links_inside(host, monkeypatch, name):
    _isolated(host, monkeypatch)
    root = acceptance.Workspace(host.temp, "bench").folder
    (victim := host.root / "victim").mkdir()
    (root / name).parent.mkdir(exist_ok=True)
    _link(root / name, victim)
    host.environment |= {setting: str(root / part) for setting, part in bench_pickup.SETTINGS.items()}
    done = _run(host, "benchmarks/baseline_start.py", BACKEND)
    assert done.returncode == acceptance.UNSAFE and not list(victim.iterdir()), done.stderr


@pytest.mark.skipif(os.name == "nt", reason="Windows 的掛載點是重新解析點，由連結的測試涵蓋")
@pytest.mark.parametrize("unreadable", [False, True])
def test_cleanup_does_not_enter_a_mount_point(host, monkeypatch, unreadable):
    _isolated(host, monkeypatch)
    folder = acceptance.Workspace(host.temp, "bench").folder
    (folder / "deep" / "mounted").mkdir(parents=True)
    (folder / "deep" / "mounted" / "formal.jpg").write_text("formal")
    mounted, real = (folder / "deep" / "mounted").stat().st_ino, acceptance_files._mount

    def mount(fd):
        if os.fstat(fd).st_ino != mounted:
            return real(fd)
        if unreadable:
            raise acceptance_files.NotSameError("x")
        return -1
    monkeypatch.setattr(acceptance_files, "_mount", mount)
    assert acceptance.remove_work(folder)
    assert (folder / "deep" / "mounted" / "formal.jpg").read_text() == "formal"


def test_report_folder_swapped_after_the_check_gets_no_report(host, monkeypatch):
    monkeypatch.setattr(acceptance, "product_folders", lambda: {"storage": host.formal})
    real = acceptance_files.Held.create
    swapped = []

    def create(self, name):
        if not swapped:
            swapped.append(_swapped(host.report, host.formal))
        return real(self, name)
    before = _tree(host.formal)
    monkeypatch.setattr(acceptance_files.Held, "create", create)
    acceptance.save_raw(host.report / "result.json", {"結果": 1})
    assert swapped and _tree(host.formal) == before


def test_work_that_cannot_be_removed_is_not_a_success(host, monkeypatch, capsys):
    _isolated(host, monkeypatch)
    monkeypatch.setattr(acceptance, "_left_behind", [])
    monkeypatch.setattr(acceptance, "drop_credentials", lambda: None)  # 測試程序自己的環境變數要留給之後的測試
    monkeypatch.setattr(acceptance, "remove_work", lambda *_arguments: ["PermissionError"])

    def main():
        with acceptance.Workspace(host.temp, "bench"):
            return 0
    assert acceptance.run(main) == acceptance.FAILED and "沒有刪除乾淨" in capsys.readouterr().err


def test_rename_only_touches_the_file_it_made(tmp_path):
    with acceptance_files.Held(tmp_path) as held:
        with held.create("a.part") as file:
            mine = held.created("a.part", file)
        (tmp_path / "a.part").rename(tmp_path / "kept")
        (tmp_path / "a.part").write_text("guest")
        with pytest.raises(acceptance_files.NotSameError):
            held.rename_new("a.part", "a.jpg", mine)
    assert (tmp_path / "a.part").read_text() == "guest" and not (tmp_path / "a.jpg").exists()


def test_test_photos_are_still_about_as_large_when_guests_download_them(tmp_path):
    """下載時會移除註解：大小主要來自補上的內容時，量到的會是比較小的照片。"""
    import make_test_photos
    from app import photo_metadata
    (path := tmp_path / "a.jpg").write_bytes(make_test_photos.draw(1, "A-001", 1))
    assert photo_metadata.plan_clean_photo(path).size > 0.8 * 1024 * 1024


def test_half_a_test_photo_is_never_a_whole_picture():
    import io

    import make_test_photos
    from PIL import Image
    content = make_test_photos.pad(make_test_photos.draw(1, "A-001", 0.01), 300_000)
    assert len(content) >= 299_990
    Image.open(io.BytesIO(content)).load()
    with pytest.raises(OSError):
        Image.open(io.BytesIO(content[:len(content) * 9 // 10])).load()


# ── 負載工具的結果不能遺失 ──────────────────────────────────

def _count(job, *, cancel, after=0.02, timeout=5.0):
    """量測在 after 秒後結束（取消），回傳計數與最後的例外。"""
    import asyncio
    counter = load_run.Counter({}, timeout)

    async def scene():
        task = asyncio.create_task(counter.run("照片發布", job(), cancel=cancel))
        await asyncio.sleep(after)
        task.cancel()
        return (await asyncio.gather(task, return_exceptions=True))[0]
    return counter, asyncio.run(scene())


def test_work_that_cannot_be_cancelled_is_finished_before_the_run_ends():
    import asyncio
    finished = []

    def job(error):
        async def run():
            await asyncio.sleep(0.1)
            finished.append(error)
            if error:
                raise error
        return run
    counter, ending = _count(job(None), cancel=False)
    assert finished == [None] and isinstance(ending, asyncio.CancelledError)
    counter, ending = _count(job(bench_pickup.SafetyFailure("X3")), cancel=False)
    assert isinstance(ending, bench_pickup.SafetyFailure)
    counter, ending = _count(job(RuntimeError()), cancel=False)
    assert isinstance(ending, asyncio.CancelledError) and counter.counts["照片發布"]["非預期錯誤"] == 1
    finished.clear()
    counter, ending = _count(job(None), cancel=True)
    assert not finished and isinstance(ending, asyncio.CancelledError) and not counter.counts


def test_final_check_reads_the_files_again(shop, monkeypatch):  # noqa: F811
    """量測結束後的核對：照片、磁碟上的授權檔、客人的取件碼，任何一項不對都不能通過。"""
    from app import config, pickup_access, pickup_data
    from pickup_helpers import name_of
    shop.restart()
    first, second = name_of(1), name_of(2)
    codes = {shop.take(name): name for name in (first, second)}
    load = SimpleNamespace(config=config, access=pickup_access, owners=codes, published={},
                           before={name: load_run._digest(config.INCOMING_DIR / name) for name in (first, second)})

    def verify(**changed):
        load_run.Load._verify(SimpleNamespace(**{**vars(load), **changed}))
    verify()
    with pytest.raises(bench_pickup.SafetyFailure, match="X2"):
        verify(owners=dict(zip(codes, (second, first))))
    with pytest.raises(RuntimeError, match="沒寫入"):
        verify(access=SimpleNamespace(_unsaved=True))
    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="和寫入時不同"):
        patch.setattr(pickup_data, "intact", lambda *_arguments: False)
        verify()
    (config.INCOMING_DIR / first).write_bytes(b"changed")
    with pytest.raises(bench_pickup.SafetyFailure, match="X1"):
        verify()


def test_photos_arriving_together_share_the_remaining_space(tmp_path, monkeypatch):
    free = [1000]
    monkeypatch.setattr(acceptance.shutil, "disk_usage", lambda _folder: SimpleNamespace(total=10_000, free=free[0]))
    watch = acceptance.DiskWatch(tmp_path, 500)
    assert watch.claim(300) and watch.room(200) and not watch.check()
    watch.release(300)
    watch.standing = 250
    assert watch.claim(200) and not watch.claim(200)  # 授權檔隨時可能重寫，也要算在內
    watch.release(200)
    free[0] = 10_000
    assert watch.low and not watch.room(1)  # 一旦不足就不會恢復


# ── 報告的資格與名稱 ────────────────────────────────────────

def test_another_disk_cannot_stand_for_the_formal_host(host, monkeypatch):
    real = os.stat
    args = SimpleNamespace(formal_storage=[host.formal], origin=acceptance.FORMAL_HOST)
    assert bench_pickup.test_disk(args, host.temp) == rules.SAME_DISK
    monkeypatch.setattr(bench_pickup.os, "stat", lambda path, **options: SimpleNamespace(st_dev=-1) if path == host.formal else real(path, **options))
    with pytest.raises(acceptance.AcceptanceError, match="不在同一個磁碟區"):
        bench_pickup.test_disk(args, host.temp)
    args.origin = acceptance.TEST_MACHINE
    assert bench_pickup.test_disk(args, host.temp) != rules.SAME_DISK


@pytest.mark.parametrize("change", [lambda data: data["workloads"].update(ABC234=data["workloads"]["daily"]), lambda data: data["guests"].update(ABCD2345=3),
                                    lambda data: data["workloads"]["daily"].update(title="活動 ABC234"), lambda data: data["guests"].update(AB=3),
                                    *(lambda data, title=title: data["workloads"]["daily"].update(title=title) for title in ("活動 ABC-234", "活動 abc 234", "ＡＢＣ２３４")),
                                    lambda data: data["workloads"].update(abcdef=data["workloads"]["daily"])])
def test_custom_load_names_cannot_carry_codes(tmp_path, change):
    data = load_plan.read()
    change(data)
    (path := tmp_path / "profiles.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError) as error:
        load_plan.read(path)
    assert "2345" not in str(error.value) and "ABC234" not in str(error.value)


def test_reconnection_needs_both_the_outside_and_the_state_result():
    outside = {"編號": "L13", "情境": "外部：ngrok", "判定": rules.MEASURED, "案例": "L13-2"}
    state = {"編號": "L13", "情境": rules.COMPARED, "判定": rules.PASS, "案例": "L13-2"}
    assert rules._recovered([outside, state]) == rules.PASS
    for rows in ([outside], [state], [outside, state | {"案例": "L13"}]):
        assert rules._recovered(rows).startswith(rules.UNDECIDED)
    assert rules._recovered([outside, state | {"判定": rules.FAIL}]) == rules.FAIL
    assert rules.applies("L13", acceptance.ORIGINS[acceptance.FORMAL_HOST], rules.COMPARED)
    assert not rules.applies("L13", acceptance.ORIGINS[acceptance.FORMAL_HOST], "外部：ngrok")


def test_watching_without_an_outage_proves_nothing(host, web):
    (links := host.root / "links.txt").write_text(web + "GQQDAA")
    command = ("benchmarks/bench_download.py", "--links", links, "--route", "ngrok", "--approved-test-tunnel", "--watch", 1, "--report", host.report)
    assert _run(host, *command, "--refused-expected").returncode == 2
    assert _run(host, *command).returncode == acceptance.CANNOT_DECIDE
    report = json.loads(next(host.report.glob("*.json")).read_text(encoding="utf-8"))
    assert report["標頭"]["測試案例編號"] == "L13" and report["項目結果"][0]["判定"] == rules.UNDECIDED


@pytest.mark.parametrize("answers, expected", [
    (["ok", "lost", "ok"], rules.MEASURED), (["lost"], rules.UNDECIDED), (["ok", "ok"], rules.UNDECIDED), (["ok", "busy", "ok"], rules.FAIL),
    (["ok", "lost", "other"], rules.FAIL), (["ok", "lost"], rules.FAIL)])
def test_only_a_lost_connection_is_an_outage(monkeypatch, answers, expected):
    """次數限制或服務自己的錯誤不是通道中斷；恢復後要拿到相同的照片，而且一開始就要可以下載。"""
    import bench_download as download
    results = {"ok": (download.OK, False, "a"), "other": (download.OK, False, "b"), "lost": (download.ERROR, True, ""), "busy": (download.ERROR, False, "")}
    left = list(answers)

    def fetch(*_arguments):
        result, lost, content = results[left.pop(0) if len(left) > 1 else left[0]]
        return download.Download(result, 1, 1, 1, 1, lost=lost, content=content)
    monkeypatch.setattr(download, "fetch", fetch)
    clock = [0.0]
    monkeypatch.setattr(download, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _seconds: clock.__setitem__(0, clock[0] + 1), strftime=lambda _format: ""))
    assert download._recovery(download.watch(None, 5, 5))[0] == expected


def test_a_tunnel_that_is_away_is_not_a_refusal():
    import bench_download as download

    class Away(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("ngrok-error-code", "ERR_NGROK_3200")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Away)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = download.fetch(download.Link(False, "127.0.0.1", server.server_address[1], "ABC234"), True, 5)
    finally:
        server.shutdown()
        server.server_close()
    assert (done.result, done.lost) == (download.ERROR, True)


def test_downloads_that_did_not_finish_have_no_result(monkeypatch):
    import bench_download as download

    def fetch(*_arguments):
        raise UnicodeEncodeError("ascii", "x", 0, 1, "x")
    monkeypatch.setattr(download, "fetch", fetch)
    with pytest.raises(acceptance.AcceptanceError, match="沒有全部做完"):
        download.Step([None], 2, 3, 5, False).run()


def test_every_refused_link_is_checked(host, web):
    """網址比次數多時，最後一個仍然要測到。"""
    (links := host.root / "links.txt").write_text("\n".join(web + code for code in ("GXNEAA", "GXNEAA", "GXNEAA", "GQQDAA")))
    done = _run(host, "benchmarks/bench_download.py", "--links", links, "--route", "local", "--people", 1, "--rounds", 1, "--refused-expected")
    assert done.returncode == acceptance.FAILED and "X4" in done.stdout
    links.write_text(web + "ＡＢＣ２３４", encoding="utf-8")
    assert _run(host, "benchmarks/bench_download.py", "--links", links, "--route", "local").returncode == acceptance.FAILED


# ── 第三輪審查 ──────────────────────────────────────────────

@pytest.mark.skipif(os.name == "nt", reason="Windows 的掛載點是重新解析點，由連結的測試涵蓋")
@pytest.mark.parametrize("mode", ["normal", "overwrite"])
def test_photos_are_not_sent_into_a_mounted_incoming(host, monkeypatch, mode):
    import make_test_photos
    _isolated(host, monkeypatch)
    formal = [host.formal]
    acceptance.mark_test_install(host.install, formal)
    assert _run(host, "tools/make_test_photos.py", "make", "--temp", host.temp, "--count", 1, "--size-mb", 0.05, "--formal-storage", host.formal).returncode == 0
    mounted, real = (host.install / "incoming").stat().st_ino, acceptance_files._mount
    monkeypatch.setattr(acceptance_files, "_mount", lambda fd: -1 if os.fstat(fd).st_ino == mounted else real(fd))
    (victim := host.install / "incoming" / "guest.jpg").write_bytes(b"guest")
    args = SimpleNamespace(source=next(host.temp.glob("photobooth-photos-*")), storage=host.install, formal_storage=formal, mode=mode, target="guest.jpg")
    with pytest.raises(acceptance.UnsafePathError, match="掛載點"):
        make_test_photos._send(args)
    assert victim.read_bytes() == b"guest" and len(list(victim.parent.iterdir())) == 1


def test_a_folder_swapped_in_before_it_was_held_is_never_marked(host, monkeypatch):
    """建立工作資料夾之後、拿住之前被換成有照片的資料夾：不能標記，也就不會被清理。"""
    _isolated(host, monkeypatch)
    real = acceptance._make_private  # Windows 不經過 Held.make_folder

    def make(parent, name):
        real(parent, name)
        (parent.path / name).rename(host.root / "moved")
        (parent.path / name).mkdir(mode=0o700)
        (parent.path / name / "guest.jpg").write_bytes(b"guest")
    monkeypatch.setattr(acceptance, "_make_private", make)
    with pytest.raises(acceptance.UnsafePathError, match="調換"):
        acceptance.Workspace(host.temp, "probe")
    folder = next(host.temp.glob("photobooth-probe-*"))
    assert [path.name for path in folder.iterdir()] == ["guest.jpg"]
    with pytest.raises(acceptance.UnsafePathError):
        acceptance.remove_work(folder)


def test_lock_probe_never_writes_into_an_existing_file(tmp_path):
    import check_host
    (tmp_path / "work").mkdir()
    (victim := tmp_path / "guest.jpg").write_bytes(b"guest photo")
    with acceptance_files.Held(tmp_path / "work") as work:
        assert check_host._lock_probe(work).state == check_host.OK
        (tmp_path / "work" / "lock").unlink()
        os.link(victim, tmp_path / "work" / "lock")
        with pytest.raises(FileExistsError):
            check_host._lock_probe(work)
    assert victim.read_bytes() == b"guest photo"


@pytest.mark.skipif(os.name == "nt", reason="Windows 拿住的資料夾不能改名")
def test_a_service_folder_that_disappears_stops_the_measurement(host, monkeypatch):
    root, ground = _ground(host, monkeypatch)
    try:
        ground.check()
        (root / "private").rename(root / "gone")
        with pytest.raises(acceptance.UnsafePathError):
            ground.check()
    finally:
        ground.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX 的改名分成兩步")
def test_rename_keeps_both_names_when_the_source_was_swapped(tmp_path, monkeypatch):
    (tmp_path / "a.tmp").write_bytes(b"mine")
    with acceptance_files.Held(tmp_path) as folder:
        mine, real = acceptance_files.identity(folder.info("a.tmp")), os.link

        def link(*arguments, **options):
            real(*arguments, **options)
            (tmp_path / "a.tmp").rename(tmp_path / "moved")
            (tmp_path / "a.tmp").write_bytes(b"guest")
        monkeypatch.setattr(acceptance_files.os, "link", link)
        with pytest.raises(acceptance_files.NotSameError):
            folder.rename_new("a.tmp", "a.jpg", mine)
    assert (tmp_path / "a.tmp").read_bytes() == b"guest" and (tmp_path / "a.jpg").read_bytes() == b"mine"


def test_low_space_does_not_hide_a_safety_failure(host, monkeypatch):
    _isolated(host, monkeypatch)
    root = acceptance.Workspace(host.temp, "bench").folder
    monkeypatch.setattr(bench_pickup, "isolated_root", lambda *_arguments: root)

    def run(_args, samples):
        samples["照片發布"] = [1.0]
        bench_pickup.watch._low.set()
        return {"安全性": ["X1"], "次數": {}}
    assert bench_pickup.child(SimpleNamespace(reserve_bytes=0, standing_bytes=0), run) == 0
    result = json.loads((root / "result.json").read_text(encoding="utf-8"))
    assert result["安全性"] == ["X1"] and "停止" in result and result["原始樣本"] == {"照片發布": [1.0]}
    measured = bench_report.alone(load_plan.Scale(20, 20, 0), result)
    assert {row["判定"] for row in bench_report.judge(measured, ["P1"])} == {rules.FAIL}


def test_a_request_that_had_already_failed_is_counted_when_the_run_ends():
    import asyncio

    async def failed():
        raise RuntimeError

    async def scene():
        counter = load_run.Counter({}, 5)
        task = asyncio.create_task(counter.run("取件原圖", failed()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)  # 請求已經做完，結果還沒有被處理
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return counter
    assert asyncio.run(scene()).counts["取件原圖"]["非預期錯誤"] == 1


def test_a_later_error_does_not_replace_a_safety_failure():
    import asyncio
    jobs = [(0, bench_pickup.SafetyFailure("X3")), (0.1, RuntimeError())]

    async def photo():
        pause, error = jobs.pop(0)
        await asyncio.sleep(pause)
        raise error
    with pytest.raises(bench_pickup.SafetyFailure):
        asyncio.run(load_run.Load._camera(SimpleNamespace(_photo=photo), 0.05, 2))


def test_background_check_includes_the_space_already_promised(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance.shutil, "disk_usage", lambda _folder: SimpleNamespace(total=10_000, free=1000))
    watch = acceptance.DiskWatch(tmp_path, 500)
    watch.standing = 600
    assert watch.check() and watch.low


def test_codes_cannot_be_written_without_enough_space(host, monkeypatch):
    root, ground = _ground(host, monkeypatch)
    monkeypatch.setattr(bench_pickup, "ground", ground)
    watch = acceptance.DiskWatch(root, 0)
    monkeypatch.setattr(bench_pickup, "watch", watch)
    monkeypatch.setattr(acceptance.shutil, "disk_usage", lambda _folder: SimpleNamespace(total=10_000, free=10))
    try:
        with pytest.raises(bench_pickup.Stopped):
            bench_pickup.put_codes(SimpleNamespace(PHOTO_CODES_FILE=Path("photo_codes.json")), "x" * 100)
    finally:
        ground.close()
    assert not (root / "storage" / "photo_codes.json").exists()


def test_a_deadline_passed_while_waiting_for_the_lock_is_set_again(monkeypatch):
    """期限改成馬上就到時，等授權鎖的期間可能已經超過；量測不能因此中斷，其他拒絕的原因仍然要停止。"""
    from app.pickup_access import ChangedError
    from app.pickup_sessions import WouldExpireError
    monkeypatch.setattr(bench_pickup.time, "time", lambda: 1000.9)
    asked = []

    def change(ends):
        asked.append(ends)
        if len(asked) < 3:
            raise WouldExpireError("", "")
    bench_pickup.end_soon(change)
    assert asked == [1001, 1002, 1004]

    def refuse(error):
        asked.append(error)
        raise error
    asked.clear()
    with pytest.raises(WouldExpireError):
        bench_pickup.end_soon(lambda _ends: refuse(WouldExpireError("", "")))
    assert len(asked) == 5
    asked.clear()
    with pytest.raises(ChangedError):
        bench_pickup.end_soon(lambda _ends: refuse(ChangedError("")))
    assert len(asked) == 1
