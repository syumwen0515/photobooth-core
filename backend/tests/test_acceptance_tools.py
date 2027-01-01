"""驗收工具的安全性：測試資料的隔離與清理、磁碟保留、報告不含機密、判定順序，以及唯讀工具真的不寫入。"""
import json
import os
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
import acceptance_host  # noqa: E402
import acceptance_rules as rules  # noqa: E402
import bench_pickup  # noqa: E402
import bench_report  # noqa: E402
import load_plan  # noqa: E402
import load_run  # noqa: E402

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
    rmtree, calls = shutil.rmtree, []

    def once(path):
        calls.append(path)
        if len(calls) == 2:
            raise PermissionError
        rmtree(path)
    monkeypatch.setattr(acceptance.shutil, "rmtree", once)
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


def test_simulated_and_wrong_place_reports_do_not_count(host):
    def report(name, origin, code):
        (host.report / name).write_text(json.dumps({"標頭": {"資料來源": acceptance.ORIGINS[origin]}, "項目結果": [
            {"編號": code, "情境": "x", "判定": rules.PASS, "說明": ""}]}), encoding="utf-8")
    report("1.json", acceptance.SIMULATED, "T1")
    report("2.json", acceptance.TEST_MACHINE, "T2")
    report("3.json", acceptance.TEST_MACHINE, "P1")
    report("4.json", acceptance.FORMAL_HOST, "P2")
    assert set(rules.collect(host.report)) == {"T2", "P2"}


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

def test_load_run_counts_every_result_and_checks_safety(host):
    done = _run(host, "benchmarks/bench_pickup_sessions.py", "--temp", host.temp, "--scale", "60:20:50", "--profile", "stress-B1", "--load-seconds", 4,
                "--photo-mb", 0.05, "--report", host.report)
    assert done.returncode == acceptance.CANNOT_DECIDE, done.stdout + done.stderr  # 樣本不足不是通過
    report, = (json.loads(path.read_text(encoding="utf-8")) for path in host.report.glob("*.json"))
    found, = report["情境"]
    assert found["分類"] == "B" and not found["違反的安全性"]
    assert {"取件縮圖", "取件原圖", "LINE 查詢", "照片發布", "單筆延長", "場次切換", "整場延長", "整場縮短", "整場停用"} <= found["次數"].keys()
    assert sum(count["非預期錯誤"] + count["逾時"] for count in found["次數"].values()) == 0
    assert found["次數"]["停用或過期中的取件"]["預期的拒絕"] > 0
    assert len(found["資源變化"]) >= 2 and "磁碟寫入毫秒" in found["資源變化"][0]
    assert report["標頭"]["負載參數"]["同時取件人數"] == 30 and report["標頭"]["資料來源"] == acceptance.ORIGINS["simulated"]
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
            photo = "GOODAA" in self.path
            body = b"x" * 5000
            self.send_response(404 if "GONEAA" in self.path else 200)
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


@pytest.mark.parametrize("code, extra, exit_code, counted", [("GOODAA", [], 0, "成功"), ("HTMLAA", [], 1, "非預期錯誤"), ("GONEAA", [], 1, "非預期錯誤"),
                                                             ("GONEAA", ["--refused-expected"], 0, "預期的拒絕")])
def test_downloads_are_counted_without_revealing_the_link(host, web, code, extra, exit_code, counted):
    (links := host.root / "links.txt").write_text(web + code)
    done = _run(host, "benchmarks/bench_download.py", "--links", links, "--route", "ngrok", "--approved-test-tunnel", "--people", 1, 5, "--rounds", 4,
                "--report", host.report, *extra)
    assert done.returncode == exit_code, done.stdout + done.stderr
    report, = (json.loads(path.read_text(encoding="utf-8")) for path in host.report.glob("*.json"))
    assert [step["原圖"]["次數"][counted] for step in report["下載"]] == [4, 4]
    assert code not in _everything(host, done) and "127.0.0.1" not in _everything(host, done)


def test_external_downloads_need_confirmation_and_local_ones_do_not_count(host, web):
    (links := host.root / "links.txt").write_text(web + "GOODAA")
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
    names = ["tools/acceptance.py", "tools/acceptance_host.py", "tools/acceptance_rules.py", "tools/check_host.py", "tools/pickup_state.py", "tools/make_test_photos.py",
             *(f"benchmarks/{path.name}" for path in (BACKEND / "benchmarks").glob("*.py"))]
    for name in names:
        code = (BACKEND / name).read_text(encoding="utf-8")
        for word in ("shutdown /", "Set-Date", "SetSystemTime", "clock_settime", "ExitWindowsEx", "diskpart", "fsutil", "w32tm /resync", "requests.post", "urlopen", "\"POST\""):
            assert word not in code, (name, word)
