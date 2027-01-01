"""驗收批次：不同主機、版本與設定的結果不會混在一起；無效的報告與還沒處理的失敗，不會得到完整的結論。"""
import json
import os
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

import test_acceptance_tools as tools
from test_acceptance_tools import host  # noqa: F401
import acceptance
import acceptance_batch
import acceptance_host
import acceptance_rules as rules
import acceptance_run
import acceptance_summary
import bench_download
import bench_report
import check_host
import load_plan

FORMAL, MACHINE, OUTSIDE = acceptance.FORMAL_HOST, acceptance.TEST_MACHINE, acceptance.EXTERNAL
RAW = "原始樣本（毫秒）"


def _step_report(step, batch, origin=FORMAL, **changed):
    """一個效能步驟的完整報告：每個項目都有足夠的樣本，判定由相同的規則算出來。"""
    names = {name for code in step.codes for name in rules.PERFORMANCE[code]["load" if step.case else "alone"]} & set(load_plan.operations_of(step.case) if step.case else [
        name for rule in rules.PERFORMANCE.values() for name in rule["alone"]])
    samples = {name: [1.0] * max(rule["min_samples"] for rule in rules.PERFORMANCE.values()) for name in names}
    required = load_plan.operations_of(step.case) if step.case else ()
    counts = {name: {"成功": len(samples.get(name, [])) or 1, "預期的拒絕": 0, "非預期錯誤": 0, "逾時": 0} for name in required}
    samples |= {name: [1.0] for name in required if name not in samples}
    measured = bench_report.Measured(step.scenario, step.case.kind if step.case else "A", step.case is not None, samples, counts, [], False, [], 0, required)
    report = tools._official(origin, step.codes[0], batch, **{"工具": "bench_pickup" if step.codes == ("P13",) else "bench_pickup_sessions", **changed})
    return {"標頭": report["標頭"], "主機": {}, "情境": [{"名稱": step.scenario, "分類": measured.kind, "中途停止": False, "違反的安全性": [], "不屬於單一操作的錯誤": 0,
            "次數": counts, "摘要（毫秒）": {}, RAW: samples, "資源變化": []}], "項目結果": bench_report.judge(measured, list(step.codes))}


def _steps():
    return {step.name: step for step in load_plan.steps(load_plan.read())}


def _checks(batch, state=check_host.OK):
    found = [check_host.Finding(code, "檢查", state, "x") for code in rules.CASES if code.startswith("E")]
    return {"標頭": tools._official(FORMAL, "T1", batch, 工具="check_host", 測試案例編號="E0")["標頭"],
            "檢查": [{"編號": one.case, "項目": one.name, "結果": one.state, "說明": one.detail} for one in found], "項目結果": check_host.verdicts(found)}


def _manual(batch, code, passed=True, origin=FORMAL):
    result = rules.judge_case(code, True, passed)
    return {"標頭": tools._official(origin, "T1", batch, 工具="manual_record", 測試案例編號=code)["標頭"], "分項": result.rows(),
            "項目結果": [{"編號": code, "情境": rules.MANUAL, "判定": result.status, "說明": "x"}]}


def _state(batch, code, origin, controlled=True, problems=(), **changed):
    """測試前後比對的報告。"""
    result = rules.judge_case(code.partition("-")[0], True, controlled, [problem for problem in problems if problem in rules.SAFETY])
    report = tools._official(origin, "T1", batch, **{"測試案例編號": code, **changed})
    return report | {"問題": [{"檢查": "照片", "規則": rule, "照片代號": "", "說明": "x"} for rule in problems], "分項": result.rows(),
                     "項目結果": [{"編號": code.partition("-")[0], "情境": rules.COMPARED, "判定": result.status, "說明": ""}]}


def _recovery(batch, case):
    outage = {"觀察秒數": 60, "嘗試": 10, "失敗": 2, "每次中斷秒數": [5.0], "結束時仍然中斷": False, "開始時可以下載": True, "服務回應錯誤": 0}
    return {"標頭": tools._official(OUTSIDE, "L11", batch, 測試案例編號=case)["標頭"], "路徑": bench_download.ROUTES["ngrok"], "下載": [], "中斷觀察": outage, "違反的安全性": [],
            "項目結果": bench_download.results("ngrok", [], outage)}


def _refused(batch, opened):
    """外部裝置確認應該拒絕的取件碼；opened：有沒有可以下載的。"""
    report = tools._official(OUTSIDE, "L11", batch)
    for kind in ("縮圖", "原圖"):
        report["下載"][0][kind] = {"次數": {"成功": int(opened), "預期的拒絕": int(not opened), "非預期錯誤": 0, "逾時": 0}, "錯誤種類": {},
                                **{name: [1.0] * opened for name in ("每人 MB/秒", "連線毫秒", "首位元組毫秒", "完整下載毫秒")}}
    return report | {"違反的安全性": ["X4"] if opened else [], "項目結果": bench_download.results("ngrok", report["下載"], None, 2 if opened else 0, True)}


@pytest.fixture
def done(host):  # noqa: F811
    """全部必要項目都已經完成的批次：之後加入任何一份有問題的報告，都不能再是「具備送審條件」。"""
    formal, machine, outside = (tools._batch(host, role) for role in (FORMAL, MACHINE, OUTSIDE))
    host.files = {}

    def put(name, report, batch):
        host.files[name] = tools._write(host, report, batch)
    put("E", _checks(formal), formal)
    for name, step in _steps().items():
        put(name, _step_report(step, formal), formal)
    for code, case in rules.CASES.items():
        if case["class"] in ("decision", "approval", "optional") or code.startswith("E") or code in rules.EXTERNAL_CASES:
            continue
        batch, origin = (formal, FORMAL) if "正" in case["level"] or "測" not in case["level"] else (machine, MACHINE)
        put(code, _manual(batch, code, origin=origin) if rules.recordable(code) else _state(batch, code, origin, controlled=case["class"] != "known-limit"), batch)
    put("L11", tools._official(OUTSIDE, "L11", outside), outside)
    put("L13", _recovery(outside, "L13-1"), outside)
    put("L13-state", _state(formal, "L13-1", FORMAL), formal)
    host.batches = SimpleNamespace(formal=formal, machine=machine, outside=outside)
    summary = tools._summary(host)
    assert summary.ready, summary.text()
    return host


def _other_host(host, name="second", **about):  # noqa: F811
    """另一台正式主機：自己的批次資料夾與主機編號。"""
    other = tools._batch(host, FORMAL, name)
    assert other.host != tools._batch(host).host and other.run != tools._batch(host).run
    other.about.update(about)
    return other


def _blocked(host, kind=None):  # noqa: F811
    summary = tools._summary(host)
    text = summary.text()
    assert not summary.ready and "是否具備送審條件：否" in text, text
    assert kind is None or kind in {item.kind for item in summary.items} and kind in text, text
    return summary


# ── 主機與批次的隔離 ────────────────────────────────────────

@pytest.mark.parametrize("environment", [{}, {"處理器": "Another CPU", "實體記憶體 GB": 8, "磁碟大小 GB": 256}])
def test_hosts_never_complete_each_other(host, environment):  # noqa: F811
    """相同的程式、相同的負載設定，只有主機不同（硬體相同或不同）：兩台各做一半，任何一台都沒有完成。"""
    mine, other = tools._batch(host), _other_host(host)
    other.about["環境"] = other.about["環境"] | environment
    steps = list(_steps().values())
    for number, step in enumerate(steps):
        batch = (mine, other)[number % 2]
        tools._write(host, _step_report(step, batch), batch, registered=batch is mine)
    (host.root / "second-report").mkdir()
    for path in host.report.iterdir():
        shutil.copy2(path, host.root / "second-report")
    summary = tools._summary(host)
    left = {code for code, _title, _status in summary.missing}
    assert left >= set(rules.PERFORMANCE) and len(summary.accepted) == (len(steps) + 1) // 2
    assert {item.kind for item in summary.items} == {acceptance_summary.ACCEPTED, acceptance_summary.OTHER_HOST}
    half = acceptance_summary.summarize(host.root / "second-report", acceptance_batch.Batch(other.folder))
    assert acceptance_summary.OTHER_HOST in {item.kind for item in half.items} and not half.ready


def test_a_batch_folder_is_bound_to_its_device_and_environment(host, monkeypatch):  # noqa: F811
    batch = tools._batch(host)
    settings = acceptance.settings_digest()
    batch.require_same(settings)
    shutil.copytree(batch.folder, host.root / "copied")
    with pytest.raises(acceptance.AcceptanceError, match="複製"):
        acceptance_batch.Batch(host.root / "copied")
    with pytest.raises(acceptance.AcceptanceError, match="負載設定雜湊"):
        batch.require_same("0" * 64)
    with pytest.raises(acceptance.AcceptanceError, match="formal-host"):
        batch.header(MACHINE, settings)
    monkeypatch.setattr(acceptance, "code_digest", lambda: "0" * 64)
    with pytest.raises(acceptance.AcceptanceError, match="程式內容雜湊"):
        batch.require_same(settings)
    monkeypatch.undo()
    monkeypatch.setattr(acceptance_host, "cpu_model", lambda: "Another CPU")
    with pytest.raises(acceptance.AcceptanceError, match="處理器"):  # 換了硬體：之前的證據要重新評估
        batch.require_same(settings)


def test_batch_files_do_not_identify_the_computer(host):  # noqa: F811
    first, second = tools._batch(host), _other_host(host)
    assert first.host != second.host  # 隨機產生：同一台電腦重新建立也不同，不能由硬體反推
    text = (first.folder / "batch.json").read_text(encoding="utf-8")
    assert acceptance._identity_in(text, ()) is None and str(host.root) not in text
    assert set(json.loads(text)["環境"]) <= set(acceptance_batch.ENVIRONMENT)


def test_official_reports_need_a_batch_and_simulated_ones_cannot_join(host):  # noqa: F811
    batch = tools._batch(host)
    args = SimpleNamespace(case="E0", commit=None, report=host.report, origin=FORMAL, batch=None)
    with pytest.raises(acceptance.AcceptanceError, match="--batch"):
        acceptance.Report("check_host", args, "x")
    args.batch, args.origin = batch.folder, acceptance.SIMULATED
    with pytest.raises(acceptance.AcceptanceError, match="模擬"):
        acceptance.Report("check_host", args, "x")


def test_a_saved_report_is_registered_first(host, monkeypatch):  # noqa: F811
    batch = tools._batch(host)
    args = SimpleNamespace(case="L1", commit=None, report=host.report, origin=FORMAL, batch=batch.folder)
    content = {key: value for key, value in _manual(batch, "L1").items() if key != "標頭"}
    report = acceptance.Report("manual_record", args, "x")
    real = acceptance.Held.create

    def fail(self, name):
        if name.endswith(".json") and name.startswith("manual_record"):
            raise OSError("disk")
        return real(self, name)
    monkeypatch.setattr(acceptance.Held, "create", fail)
    with pytest.raises(OSError):
        report.save(host.report, content, acceptance_batch.SCHEMA, [])
    monkeypatch.setattr(acceptance.Held, "create", real)
    assert [item.kind for item in tools._summary(host).invalid] == [acceptance_summary.MISSING]
    path = acceptance.Report("manual_record", args, "x").save(host.report, content, acceptance_batch.SCHEMA, [])[0]
    assert {row["判定"] for row in tools._summary(host).rows["L1"]} == {rules.PASS} and batch.run[:8] in path.name


# ── 審查要求的 10 種情況 ────────────────────────────────────

def test_1_one_good_and_one_damaged_report(done):
    path = tools._write(done, _manual(done.batches.formal, "L1"), done.batches.formal)
    path.write_bytes(path.read_bytes()[:200])
    summary = _blocked(done, acceptance_summary.DAMAGED)
    assert not summary.missing and len(summary.invalid) == 1  # 其他的全部完成，仍然不能是完整的結論
    path.unlink()
    _blocked(done, acceptance_summary.MISSING)


def test_2_one_good_and_one_safety_failure(done):
    formal = done.batches.formal
    failed = _state(formal, "C1", FORMAL, False, ["X1"])
    tools._write(done, failed, formal)
    number = failed["標頭"]["報告編號"]
    assert _blocked(done).unsafe_ids() == {number}
    tools._write(done, _state(formal, "C1", FORMAL), formal)  # 新的成功報告不能直接蓋過去
    summary = _blocked(done)
    assert [failure.state for failure in summary.failures] == [acceptance_summary.OPEN] and number in summary.text()
    formal.handle(number, "environment", True)  # 成功在處理之前：只是歷史紀錄
    assert [failure.state for failure in _blocked(done).failures] == [acceptance_summary.WAITING]
    tools._write(done, _state(formal, "C1", FORMAL), formal)
    assert tools._summary(done).ready and [failure.state for failure in tools._summary(done).failures] == [acceptance_summary.FIXED]
    again = _state(formal, "C1", FORMAL, False, ["X1"])
    tools._write(done, again, formal)
    formal.handle(again["標頭"]["報告編號"], "environment", True)  # 只登記處理、還沒有重新驗收
    assert {failure.state for failure in _blocked(done).unresolved} == {acceptance_summary.WAITING}  # 又失敗了，第一次的修正也要重新證明


@pytest.mark.parametrize("remove", [lambda report: report["標頭"].pop("受測主機編號"), lambda report: report["標頭"].pop("驗收批次"), lambda report: report.pop("分項"),
                                    lambda report: report.pop("項目結果")])
def test_3_missing_fields(done, remove):
    report = _manual(done.batches.formal, "L1")
    remove(report)
    path = done.report / f"manual_record-L1-20270101-000000-{done.batches.formal.run[:8]}-{report['標頭']['報告編號']}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert len(_blocked(done, acceptance_summary.INCOMPLETE).invalid) == 1


def test_4_verdict_that_does_not_match_its_samples(done):
    step = _steps()["alone-200:200"]
    report = _step_report(step, done.batches.formal)
    report["情境"][0][RAW]["單筆延長"] = [900.0] * 2000
    tools._write(done, report, done.batches.formal)
    _blocked(done, acceptance_summary.MISMATCH)
    done.files["E"].write_text(done.files["E"].read_text(encoding="utf-8") + " ", encoding="utf-8")
    _blocked(done, acceptance_summary.CHANGED)


def test_5_simulated_reports_are_only_listed(done):
    step = _steps()["alone-200:200"]
    tools._write(done, _step_report(step, done.batches.formal, acceptance.SIMULATED, 驗收批次="沒有", 執行裝置編號="沒有", 受測主機編號="沒有"), done.batches.formal, registered=False)
    summary = tools._summary(done)
    assert summary.ready and [item.kind for item in summary.items if item not in summary.accepted] == [acceptance_summary.SIMULATED]
    done.files["alone-200:200"].unlink()
    _blocked(done)  # 模擬資料不能補上


def test_6_reports_of_another_host(done):
    step = _steps()["alone-200:200"]
    tools._write(done, _step_report(step, _other_host(done)), _other_host(done), registered=False)
    summary = tools._summary(done)
    assert summary.ready and "其他主機的歷史報告：1 份" in summary.text()
    unsafe = _step_report(step, _other_host(done))
    unsafe["情境"][0]["違反的安全性"] = ["X1"]
    tools._write(done, unsafe, _other_host(done), registered=False)
    assert unsafe["標頭"]["開始時間"] == "2027-01-01 00:00:00 +0800"
    summary = _blocked(done)  # 別台主機的安全性失敗：這台沒有在之後重新驗收同一項目之前，不能當作沒有發生
    assert [failure.state for failure in summary.failures] == [acceptance_summary.HISTORY]


@pytest.mark.parametrize("changed, kind", [({"程式內容雜湊": "0" * 64}, acceptance_summary.OTHER_VERSION), ({"負載設定雜湊": "0" * 64}, acceptance_summary.OTHER_SETTINGS),
                                           ({"環境": {"處理器": "x"}}, acceptance_summary.OTHER_ENVIRONMENT),
                                           ({"負載參數": {"每張新照片 MB": 0.1, "測試磁碟": rules.SAME_DISK}}, acceptance_summary.OTHER_SETTINGS)])
def test_7_reports_of_another_version_or_load(done, changed, kind):
    formal, step = done.batches.formal, _steps()["alone-200:200"]
    done.files["alone-200:200"].write_bytes(tools._write(done, _step_report(step, formal, **changed), formal).read_bytes())
    summary = _blocked(done, kind)
    assert {"P1", "P2"} <= {code for code, _title, _status in summary.missing}


def test_8_safety_failures_from_an_unexpected_place(done):
    """測試機量到效能情境的安全性失敗：測試機的效能結果不能採用，但失敗不能消失。"""
    machine, step = done.batches.machine, _steps()["alone-200:200"]
    report = _step_report(step, machine, MACHINE)
    report["情境"][0]["違反的安全性"] = ["X1"]
    measured = report["情境"][0]
    report["項目結果"] = bench_report.judge(bench_report.Measured(measured["名稱"], "A", False, measured[RAW], {}, ["X1"], False, [], 0, ()), list(step.codes))
    tools._write(done, report, machine)
    summary = _blocked(done, acceptance_summary.WRONG_PLACE)
    assert summary.unsafe_ids() == {report["標頭"]["報告編號"]}


def test_8b_a_refused_code_has_to_be_checked_again_on_the_same_route(done):
    formal, outside = done.batches.formal, done.batches.outside
    opened = _refused(outside, True)
    tools._write(done, opened, outside)
    number = opened["標頭"]["報告編號"]
    assert _blocked(done).unsafe_ids() == {number}
    outside.retest(formal.handle(number, "environment", True))
    tools._write(done, tools._official(OUTSIDE, "L11", outside), outside)  # 一般下載成功，不能證明會拒絕
    _blocked(done)
    tools._write(done, _refused(outside, False), outside)
    assert tools._summary(done).ready


def test_9_reconnection_from_different_batches(done):
    """外部裝置屬於另一個批次時，不能和這台主機的狀態比對配對。"""
    other = tools._batch(done, OUTSIDE, "other-outside", _other_host(done).about)
    tools._write(done, _recovery(other, "L13-1"), other, folder=done.report, registered=False)
    done.files["L13"].unlink()
    (done.report / done.batches.outside.journal).unlink()
    (done.files["L11"]).unlink()
    summary = _blocked(done, acceptance_summary.OTHER_HOST)
    assert dict((code, status) for code, _title, status in summary.missing)["L13"].startswith(rules.UNDECIDED)


@pytest.mark.parametrize("name", ["E", "alone-200:200", "alone-500:500", "alone-1000:1000", "peak-A3-1000:200", "start-1000", "T2", "O1", "L13-state", "F1", "F2"])
def test_10_required_reports_that_were_not_finished(done, name):
    """還沒有執行的項目：沒有報告，也沒有登記。"""
    done.files[name].unlink()
    journal = done.batches.formal.folder / done.batches.formal.journal
    for path in (journal, done.report / done.batches.machine.journal):
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if done.files[name].stem.rpartition("-")[2] not in line]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    summary = _blocked(done)
    assert summary.missing and not summary.invalid and not summary.unresolved


# ── 處理與重新驗收的先後 ────────────────────────────────────

PASSED, BROKEN, HANDLED = "成功", "失敗", "處理"


@pytest.mark.parametrize("events, states", [
    ((BROKEN, PASSED, HANDLED), [acceptance_summary.WAITING]),
    ((BROKEN, HANDLED, PASSED), [acceptance_summary.FIXED]),
    ((BROKEN, HANDLED, BROKEN), [acceptance_summary.WAITING, acceptance_summary.OPEN]),
    ((BROKEN, PASSED, HANDLED, PASSED), [acceptance_summary.FIXED]),
    ((PASSED, BROKEN), [acceptance_summary.OPEN]),                                        # 歷史成功，最新失敗
    ((BROKEN, HANDLED, PASSED, BROKEN), [acceptance_summary.WAITING, acceptance_summary.OPEN]),  # 又失敗：之前的成功不再是最新結果
    ((BROKEN, HANDLED, PASSED, BROKEN, HANDLED), [acceptance_summary.WAITING, acceptance_summary.WAITING]),
    ((BROKEN, HANDLED, PASSED, BROKEN, HANDLED, PASSED), [acceptance_summary.FIXED, acceptance_summary.FIXED]),
    ((BROKEN, HANDLED, PASSED, HANDLED), [acceptance_summary.WAITING]),                    # 最後一次處理之後還沒有重新驗收
])
def test_only_a_success_after_the_handling_closes_a_failure(done, monkeypatch, events, states):
    """全部事件都在同一秒：先後只看登記紀錄。"""
    monkeypatch.setattr(acceptance_batch, "_now", lambda: "2027-01-01 00:00:00 +0800")
    formal, failed = done.batches.formal, []
    for event in events:
        if event == HANDLED:
            formal.handle(failed[-1], "environment", True)
            continue
        report = _state(formal, "C1", FORMAL, event == PASSED, () if event == PASSED else ["X1"])
        tools._write(done, report, formal)
        failed += [report["標頭"]["報告編號"]] if event == BROKEN else []
    summary = tools._summary(done)
    found = {failure.item.id: failure.state for failure in summary.failures}
    assert [found[number] for number in failed] == states
    assert summary.ready == all(state == acceptance_summary.FIXED for state in states)
    text = summary.text()  # 原本的失敗與每一次處理都留著
    assert all(number in text for number in failed) and text.count("處理編號") == events.count(HANDLED)


def _handled(done, report, batch):
    tools._write(done, report, batch)
    return done.batches.formal.handle(report["標頭"]["報告編號"], "environment", True)


def _only_failure(done):
    (failure,) = tools._summary(done).failures
    return failure.state


def test_another_device_has_to_prove_that_it_measured_after_the_handling(done):
    """時間晚不算證明：那台裝置要先登記處理時才產生的編號。"""
    outside = done.batches.outside
    code = _handled(done, _refused(outside, True), outside)
    late = _refused(outside, False)
    late["標頭"]["開始時間"] = "2030-01-01 00:00:00 +0800"
    tools._write(done, late, outside)
    assert _only_failure(done) == acceptance_summary.WAITING and "retest" in _blocked(done).text()
    outside.retest("0" * 16)  # 不是這次處理的編號
    tools._write(done, _refused(outside, False), outside)
    assert _only_failure(done) == acceptance_summary.WAITING
    outside.retest(code)
    tools._write(done, _state(done.batches.machine, "T2", MACHINE), done.batches.machine)
    assert _only_failure(done) == acceptance_summary.WAITING  # 登記之後還沒有量測
    early = _refused(outside, False)
    early["標頭"]["開始時間"] = "2020-01-01 00:00:00 +0800"  # 這台裝置的時間不準，不影響先後
    tools._write(done, early, outside)
    assert _only_failure(done) == acceptance_summary.FIXED
    tools._write(done, tools._official(OUTSIDE, "L11", outside), outside)  # 一般下載也要在失敗之後重新量測
    assert tools._summary(done).ready


def test_old_handling_records_without_a_code(done):
    """舊紀錄：同一份登記紀錄仍然有先後；別的裝置無法證明，不能宣告已修正。"""
    formal, outside = done.batches.formal, done.batches.outside
    for batch, bad, good in ((formal, _state(formal, "C1", FORMAL, False, ["X1"]), _state(formal, "C1", FORMAL)), (outside, _refused(outside, True), _refused(outside, False))):
        tools._write(done, bad, batch)
        formal._append({"種類": "處理", "報告編號": bad["標頭"]["報告編號"], "批次": formal.run, "裝置": formal.device, "時間": "2020-01-01 00:00:00 +0800", "原因": "x", "專案擁有者同意": True})
        outside.retest("")
        tools._write(done, good, batch)
    assert {failure.item.device: failure.state for failure in _blocked(done).failures} == {formal.device: acceptance_summary.FIXED, outside.device: acceptance_summary.WAITING}


def test_a_safety_failure_handled_without_the_owner_stays_open(done):
    formal = done.batches.formal
    report = _state(formal, "C1", FORMAL, False, ["X1"])
    tools._write(done, report, formal)
    formal.handle(report["標頭"]["報告編號"], "environment", False)
    tools._write(done, _state(formal, "C1", FORMAL), formal)
    assert _only_failure(done) == acceptance_summary.OPEN and not tools._summary(done).ready


def test_another_test_machine_needs_the_same_environment(done):
    formal, machine = done.batches.formal, done.batches.machine
    code = _handled(done, _state(machine, "T2", MACHINE, False, ["X1"]), machine)
    tools._write(done, _state(formal, "T2", FORMAL), formal)  # 只能在測試機執行，正式主機的結果不算
    other = tools._batch(done, MACHINE, "machine-2")
    for environment, state in (({**other.about["環境"], "處理器": "Another CPU"}, acceptance_summary.WAITING), (machine.about["環境"], acceptance_summary.FIXED)):
        other.about["環境"] = environment
        other._append = lambda line, real=type(other)._append: real(tools._batch(done, MACHINE, "machine-2"), line)
        other.retest(code)
        tools._write(done, _state(other, "T2", MACHINE), other)
        assert _only_failure(done) == state


def test_a_failure_of_another_host_is_not_declared_fixed(done):
    formal, other = done.batches.formal, _other_host(done)
    report = _state(other, "C1", FORMAL, False, ["X1"])
    tools._write(done, report, other, registered=False)
    tools._write(done, _state(formal, "C1", FORMAL), formal)
    assert _blocked(done).failures[0].state == acceptance_summary.HISTORY and report["標頭"]["報告編號"] in tools._summary(done).open_ids()
    formal.handle(report["標頭"]["報告編號"], "environment", True)
    assert _blocked(done).failures[0].state == acceptance_summary.WAITING
    tools._write(done, _state(formal, "C1", FORMAL), formal)
    summary = tools._summary(done)
    assert summary.ready and summary.failures[0].state == acceptance_summary.ELSEWHERE and "原本的主機仍要自己處理" in summary.text()


# ── 只有正面的通過結果能解除失敗 ────────────────────────────

def _judged(report, step, safety=()):
    """改過樣本之後，用相同的規則重新判定。"""
    (part,) = report["情境"]
    part["違反的安全性"] = list(safety)
    measured = bench_report.Measured(part["名稱"], part["分類"], step.case is not None, part[RAW], part["次數"], list(safety), False, [], 0, load_plan.operations_of(step.case) if step.case else ())
    return report | {"項目結果": bench_report.judge(measured, list(step.codes))}


def _performance(name, samples=None, safety=()):
    def make(batch):
        report = _step_report(_steps()[name], batch)
        report["情境"][0][RAW].update(samples or {})
        return _judged(report, _steps()[name], safety)
    return make


SLOW, SAFE, LIMITED = _performance("start-200", {"啟動額外耗時": [9000.0] * 20}), _performance("stress-B2-200:200", safety=["X1"]), lambda batch: _state(batch, "T13", MACHINE, False, ["X4"])
EIGHT = {
    rules.PASS: (SLOW, _performance("start-200"), acceptance_summary.FIXED),
    rules.FAIL: (SLOW, SLOW, acceptance_summary.WAITING),
    rules.NOT_RUN: (SLOW, _performance("start-200", {"啟動額外耗時": []}), acceptance_summary.WAITING),
    rules.FEW: (SLOW, _performance("start-200", {"啟動額外耗時": [1.0] * 19}), acceptance_summary.WAITING),
    rules.UNDECIDED: (lambda batch: _state(batch, "C1", FORMAL, False, ["X1"]), lambda batch: _state(batch, "C1", FORMAL, None), acceptance_summary.WAITING),
    rules.WAITING: (lambda batch: _checks(batch, check_host.BAD), lambda batch: _checks(batch, check_host.HUMAN), acceptance_summary.WAITING),
    rules.LIMIT: (lambda batch: _state(batch, "T13", MACHINE, False, ["X1"]), LIMITED, acceptance_summary.REVIEW),
    rules.MEASURED: (SAFE, _performance("stress-B2-200:200"), acceptance_summary.REVIEW),
}


@pytest.mark.parametrize("status", rules.RULES["statuses"])
def test_what_each_verdict_can_close(done, status):
    """八種判定都要有明確的結果，而且單一失敗的狀態和整體送審結論一致。"""
    failed, again, state = EIGHT[status]
    batch = done.batches.machine if status == rules.LIMIT else done.batches.formal
    report = failed(batch)
    batch.retest(_handled(done, report, batch))
    after = again(batch)
    assert {row["判定"] for row in after["項目結果"]} == {status}
    tools._write(done, after, batch)
    summary = tools._summary(done)
    number = report["標頭"]["報告編號"]
    assert {failure.item.id: failure.state for failure in summary.failures}[number] == state
    assert summary.ready == (state == acceptance_summary.FIXED) == (rules.CLOSING[status] == rules.PROVES)
    if state == acceptance_summary.REVIEW:
        evidence = summary.awaiting_review()[number]
        assert evidence == [after["標頭"]["報告編號"]] and number in _blocked(done).unsafe_ids()
        done.batches.formal.review(number, evidence)
        assert tools._summary(done).ready and "專案擁有者看過" in tools._summary(done).text()
        tools._write(done, again(batch), batch)  # 之後又量測一次：要重新評估
        assert number in tools._summary(done).awaiting_review()
    else:
        assert number not in summary.awaiting_review()


def test_an_environment_failure_needs_the_tool_and_the_person(done):
    formal = done.batches.formal
    _handled(done, _checks(formal, check_host.BAD), formal)
    for code in (code for code in rules.CASES if code.startswith("E")):
        tools._write(done, _manual(formal, code), formal)
    assert _only_failure(done) == acceptance_summary.WAITING  # 人工紀錄不能代替工具的檢查
    tools._write(done, _checks(formal, check_host.HUMAN), formal)
    assert _only_failure(done) == acceptance_summary.FIXED and tools._summary(done).ready


@pytest.mark.parametrize("samples", [{"場次切換": [1.0] * 10}, {"整場停用（啟動後第一次）": [1.0] * 10}, {"整場停用": []}])
def test_part_of_a_scenario_does_not_close_the_whole_failure(done, samples):
    """一份報告有多種量測：其他項目通過，不能解除少了樣本的那一項。"""
    formal = done.batches.formal
    _handled(done, _performance("alone-200:200", safety=["X1"])(formal), formal)
    tools._write(done, _performance("alone-200:200", samples)(formal), formal)
    assert _only_failure(done) == acceptance_summary.WAITING and not tools._summary(done).ready
    tools._write(done, _performance("alone-500:200")(formal), formal)  # 另一種張數不能代替
    assert _only_failure(done) == acceptance_summary.WAITING
    tools._write(done, _performance("alone-200:200")(formal), formal)
    assert _only_failure(done) == acceptance_summary.REVIEW  # 取件判斷（P8）沒有門檻，安全性失敗不能由觀察結果自動解除


def test_the_latest_result_after_the_handling_counts(done):
    formal = done.batches.formal
    _handled(done, SLOW(formal), formal)
    tools._write(done, _performance("start-200")(formal), formal)
    assert _only_failure(done) == acceptance_summary.FIXED
    tools._write(done, _performance("start-200", {"啟動額外耗時": [1.0] * 5})(formal), formal)
    assert _only_failure(done) == acceptance_summary.WAITING and not tools._summary(done).ready


def test_a_report_that_contradicts_its_samples_is_measured_again(done):
    """報告寫「通過」，樣本卻不符合：登記處理之後，仍然不能用更早的成功代替。"""
    formal = done.batches.formal
    report = _performance("start-200")(formal)
    report["情境"][0][RAW]["啟動額外耗時"] = [9000.0] * 20
    _handled(done, report, formal)
    assert _only_failure(done) == acceptance_summary.WAITING and not _blocked(done, acceptance_summary.MISMATCH).invalid
    tools._write(done, _performance("start-200")(formal), formal)
    assert tools._summary(done).ready


def test_a_reproduced_known_limit_is_not_a_new_safety_failure(done):
    machine = done.batches.machine
    tools._write(done, LIMITED(machine), machine)
    assert tools._summary(done).ready and not tools._summary(done).failures
    tools._write(done, _state(machine, "T13", MACHINE, False, ["X4", "X1"]), machine)  # 另外違反別的安全性
    assert _only_failure(done) == acceptance_summary.OPEN


def test_a_damaged_failure_without_its_items_needs_the_owner(done):
    """只知道案例編號，不知道原本有哪些項目失敗：不能自動判斷已經全部重新驗收。"""
    formal = done.batches.formal
    report = _state(formal, "C1", FORMAL, False, ["X1"]) | {"項目結果": []}
    tools._write(done, report, formal, registered=False)
    number = report["標頭"]["報告編號"]
    formal.handle(number, "environment", True)
    tools._write(done, _state(formal, "C2", FORMAL), formal)
    assert _only_failure(done) == acceptance_summary.WAITING
    tools._write(done, _state(formal, "C1", FORMAL), formal)
    assert _only_failure(done) == acceptance_summary.REVIEW


# ── 每台主機的 Standard 與代表主機的 Full ───────────────────

def _forget(done, names):
    """像是從來沒有執行過：沒有報告，也沒有登記。"""
    journal = done.batches.formal.folder / done.batches.formal.journal
    gone = {done.files[name].stem.rpartition("-")[2] for name in names}
    for name in names:
        done.files[name].unlink()
    journal.write_text("\n".join(line for line in journal.read_text(encoding="utf-8").splitlines() if not any(number in line for number in gone)) + "\n", encoding="utf-8")


FULL_ONLY = [name for name, step in _steps().items() if not step.standard]


def test_standard_and_full_are_separate_answers(done):
    formal = done.batches.formal
    _forget(done, [*FULL_ONLY, "F1", "F2"])
    summary = _blocked(done)
    assert summary.scope.standard_done and not summary.scope.full_done and {code for code, _title, _status in summary.missing} == {"F1", "F2"}
    assert "1. 這台主機的 Standard：已完成" in summary.text() and "2. 代表主機的 Full：還沒有確認" in summary.text() and "4. 需要追加驗收的硬體差異：還沒有確認" in summary.text()
    tools._write(done, _manual(formal, "F1"), formal)
    tools._write(done, _manual(formal, "F2", False), formal)
    assert _blocked(done).scope.hardware == rules.FAIL and "有，這台主機需要追加驗收" in tools._summary(done).text()
    formal.handle(next(iter(tools._summary(done).open_ids())), "environment", False)
    tools._write(done, _manual(formal, "F2"), formal)
    assert tools._summary(done).ready


def test_reports_of_the_representative_host_never_fill_in_standard(done):
    """代表主機完成 Full，人工也確認了：這台缺少的 Standard 仍然缺少。"""
    other = _other_host(done)
    for step in _steps().values():
        tools._write(done, _step_report(step, other), other, registered=False)
    _forget(done, ["peak-A3-200:200"])
    summary = _blocked(done, acceptance_summary.OTHER_HOST)
    assert summary.scope.representative == rules.PASS and not summary.scope.standard_done and summary.scope.standard == (17, 18)


def test_unfinished_full_does_not_hide_a_safety_failure(done):
    formal = done.batches.formal
    _forget(done, [*FULL_ONLY, "F1", "F2"])
    report = _performance("stress-B1-200:200", safety=["X1"])(formal)
    tools._write(done, report, formal)
    summary = _blocked(done)
    assert summary.unsafe_ids() == {report["標頭"]["報告編號"]} and "有失敗還沒有修正" in summary.text()


# ── 登記、處理與人工紀錄 ────────────────────────────────────

def test_legacy_reports_are_only_history(done):
    report = _step_report(_steps()["alone-200:200"], done.batches.formal, 工具版本="1.0")
    for name in ("報告編號", "驗收批次", "執行裝置編號", "受測主機編號", "環境"):
        del report["標頭"][name]
    (done.report / "bench_pickup_sessions-P-20261231-000000-abcd.json").write_text(json.dumps(report), encoding="utf-8")
    summary = tools._summary(done)
    assert summary.ready and "舊版報告，沒有主機與批次編號：1 份" in summary.text()


def test_reports_without_their_journal_are_not_accepted(done):
    (done.report / done.batches.machine.journal).unlink()
    assert {item.kind for item in _blocked(done).invalid} == {acceptance_summary.UNREGISTERED}


def test_an_interrupted_line_in_the_journal_needs_the_owner(done):
    formal = done.batches.formal
    with (formal.folder / formal.journal).open("ab") as file:
        file.write(b'{"half')
    summary = _blocked(done)
    assert summary.unsafe_ids() == summary.open_ids() == {"journal-1"}
    formal.handle("journal-1", "file", True)
    assert tools._summary(done).ready


def test_handling_safety_failures_needs_the_owner(host):  # noqa: F811
    formal = tools._batch(host)
    report = _state(formal, "C1", FORMAL, False, ["X1"])
    tools._write(host, report, formal)
    number = report["標頭"]["報告編號"]
    command = ("tools/acceptance_batch.py", "handle", "--batch", formal.folder, "--report", host.report, "--reason", "test-step", "--id")
    done = tools._run(host, *command, number)  # noqa: F811
    assert done.returncode == acceptance.FAILED and "專案擁有者" in done.stderr
    assert tools._run(host, *command, "0" * 16, "--owner-approved").returncode == acceptance.FAILED
    assert tools._run(host, *command, number, "--owner-approved").returncode == 0
    assert "已處理，等待重新驗收" in tools._summary(host).text()
    review = ("tools/acceptance_batch.py", "review", "--batch", formal.folder, "--report", host.report, "--id", number)
    assert "沒有等待評估" in tools._run(host, *review, "--owner-approved").stderr
    code = tools._summary(host).journal.handlings[number][0].code
    assert tools._run(host, "tools/acceptance_batch.py", "retest", "--batch", tools._batch(host, MACHINE).folder, "--code", code).returncode == 0
    assert tools._run(host, "tools/acceptance_batch.py", "retest", "--batch", formal.folder, "--code", "x").returncode == 2
    step = _performance("stress-B2-200:200", safety=["X1"])(formal)
    formal.handle(step["標頭"]["報告編號"], "environment", True) if tools._write(host, step, formal) else None
    tools._write(host, _performance("stress-B2-200:200")(formal), formal)
    review = (*review[:-1], step["標頭"]["報告編號"])
    assert "--owner-approved" in tools._run(host, *review).stderr
    assert tools._run(host, *review, "--owner-approved").returncode == 0
    assert step["標頭"]["報告編號"] not in {failure.item.id for failure in tools._summary(host).unresolved}


def test_manual_records_only_cover_manual_items(host):  # noqa: F811
    formal = tools._batch(host)
    command = ("tools/acceptance_batch.py", "record", "--batch", formal.folder, "--report", host.report, "--origin", FORMAL, "--executed", "yes", "--conditions", "yes", "--case")
    for code in ("P1", "T1", "L11", "D1", "T15"):
        assert tools._run(host, *command, code).returncode == acceptance.FAILED, code
    assert not list(host.report.iterdir())
    done = tools._run(host, *command, "O1")  # noqa: F811
    assert done.returncode == 0, done.stdout + done.stderr
    summary = tools._summary(host)
    assert [row["判定"] for row in summary.rows["O1"]] == [rules.PASS] and not summary.invalid


def test_a_manual_record_cannot_replace_the_environment_check(host):  # noqa: F811
    formal = tools._batch(host)
    tools._write(host, _manual(formal, "E1"), formal)

    def status():
        return {code: status for code, _title, status in tools._summary(host).missing}.get("E1", rules.PASS)
    assert status() == rules.NOT_RUN
    tools._write(host, _checks(formal, check_host.HUMAN), formal)
    assert status() == rules.PASS  # 工具留下「需要人工確認」，由人工紀錄補上
    tools._write(host, _checks(formal, check_host.UNKNOWN), formal)
    assert status() == rules.UNDECIDED


def test_start_join_and_summary_commands(host):  # noqa: F811
    for name in ("one", "two", "three"):
        (host.root / name).mkdir()
    start = ("tools/acceptance_batch.py", "start", "--batch")
    done = tools._run(host, *start, host.root / "one", "--formal-storage", host.formal)  # noqa: F811
    assert done.returncode == 0, done.stdout + done.stderr
    assert tools._run(host, *start, host.root / "one", "--formal-storage", host.formal).returncode == acceptance.FAILED  # 續測不能不小心重新開始
    join = ("tools/acceptance_batch.py", "join", "--from", host.root / "one" / "batch.json", "--origin", MACHINE, "--batch", host.root / "two")
    done = tools._run(host, *join)
    assert done.returncode == 0, done.stdout + done.stderr
    first, second = (acceptance_batch.Batch(host.root / name) for name in ("one", "two"))
    assert first.run == second.run and first.host == second.host == first.device != second.device
    assert tools._run(host, "tools/acceptance_batch.py", "join", "--from", host.root / "two" / "batch.json", "--origin", MACHINE, "--batch", host.root / "three").returncode == acceptance.FAILED
    (host.formal / "incoming" / "batch").mkdir()
    assert tools._run(host, *start, host.formal / "incoming" / "batch").returncode == acceptance.UNSAFE
    done = tools._run(host, "tools/acceptance_batch.py", "summary", "--batch", host.root / "one", "--report", host.report, "--save")
    assert done.returncode == acceptance.CANNOT_DECIDE and "是否具備送審條件：否" in done.stdout and len(list(host.report.glob("summary-*.txt"))) == 1


# ── 分階段與續測 ────────────────────────────────────────────

def test_the_approved_scope():
    """核定的範圍：Standard 每台都要做；500/500 與 1000/1000 只有單獨執行與啟動；Full 另外包含大量張數與 B1、B2。"""
    steps = _steps()
    assert {name for name, step in steps.items() if step.standard} == {
        *(f"alone-{scale}" for scale in ("200:200", "500:200", "500:500", "1000:200", "1000:1000")), "start-200", "start-500", "start-1000",
        *(f"{load}-{guests}-200:200" for load in ("daily", "peak") for guests in ("A1", "A2", "A3")), *(f"{load}-A3-{scale}" for load in ("daily", "peak") for scale in ("500:200", "1000:200"))}
    large = ("5000:200", "20000:200", "5000:5000", "20000:20000")
    assert {name for name, step in steps.items() if not step.standard} == {
        *(f"alone-{scale}" for scale in large), "start-5000", "start-20000", "stress-B1-200:200", *(f"stress-B2-{scale}" for scale in ("200:200", "500:200", "1000:200", "5000:200", "20000:200", "20000:20000")),
        *(f"{load}-A3-{scale}" for load in ("daily", "peak") for scale in ("5000:200", "20000:200", "20000:20000"))}


def test_modes_cover_the_required_scenarios():
    data, steps = load_plan.read(), _steps().values()
    needed = load_plan.required_scenarios()
    assert {code: {step.scenario for step in steps if step.standard and code in step.codes} for code in rules.PERFORMANCE} == {code: set(names) for code, names in needed.items()}
    assert {(step.scale.total, step.scale.session) for step in steps if step.case or step.codes != ("P13",)} == {tuple(pair) for pair in data["scales"]}
    standard = [step for step in steps if step.standard]
    assert {step.case.guests for step in standard if step.case} == {5, 10, 20}
    full = acceptance_run.jobs("full")
    assert [job.name for job in acceptance_run.jobs("standard")] == [job.name for job in full if job.step is None or job.step.standard]


def test_dry_run_shows_time_space_and_nights(host):  # noqa: F811
    done = tools._run(host, "tools/acceptance_run.py", "--mode", "full", "--dry-run", "--hours", 8, "--temp", host.temp)  # noqa: F811
    assert done.returncode == 0 and "第 3 晚" in done.stdout and "至少要有" in done.stdout and "未包含" in done.stdout, done.stdout + done.stderr
    assert not list(host.temp.iterdir())
    for night in acceptance_run.nights(acceptance_run.jobs("full"), 8):
        assert sum(job.seconds for job in night) <= 8 * 3600
    assert tools._run(host, "tools/acceptance_run.py", "--mode", "standard").returncode == 2


def _runner(host, monkeypatch, outcome, *extra):  # noqa: F811
    """執行 standard，但由 outcome(步驟) 代替真的量測。"""
    ran, formal = [], tools._batch(host)
    jobs = {tuple(job.command): job for job in acceptance_run.jobs("standard", str(host.root / "old"))}

    def run(command):
        job = jobs[max((key for key in jobs if tuple(command[:len(key)]) == key), key=len)]
        ran.append(job.name)
        report = _checks(formal) if job.step is None else outcome(job.step, formal)
        if report is None:
            raise KeyboardInterrupt
        tools._write(host, report, formal)
        return 0
    monkeypatch.setattr(acceptance_run, "_run", run)
    arguments = ["run", "--mode", "standard", "--batch", formal.folder, "--report", host.report, "--temp", host.temp, "--baseline-source", host.root / "old", *extra]
    monkeypatch.setattr("sys.argv", list(map(str, arguments)))
    return acceptance_run.main(), ran


def test_resuming_runs_only_what_is_left(host, monkeypatch, capsys):  # noqa: F811
    stop = iter([True] * 3 + [False])
    code, ran = _runner(host, monkeypatch, lambda step, batch: _step_report(step, batch) if next(stop) else None)
    assert code == acceptance.CANNOT_DECIDE and len(ran) == 5 and "還沒有全部完成" in capsys.readouterr().out
    code, again = _runner(host, monkeypatch, _step_report)
    assert code == 0 and not set(again) & set(ran[:4]) and len(again) + 4 == len(acceptance_run.jobs("standard"))
    text = capsys.readouterr().out
    assert "不是驗收結論" in text and not tools._summary(host).ready  # Standard 全部完成，也不是送審的結論
    assert _runner(host, monkeypatch, _step_report) == (0, [])


def test_failures_are_not_run_again_by_themselves(host, monkeypatch):  # noqa: F811
    def outcome(step, batch):
        report = _step_report(step, batch)
        if step.name == "start-200":
            report["情境"][0][RAW] = {name: [9999.0] * len(values) for name, values in report["情境"][0][RAW].items()}
            part = report["情境"][0]
            report["項目結果"] = bench_report.judge(bench_report.Measured(part["名稱"], "A", False, part[RAW], {}, [], False, [], 0, ()), ["P13"])
        return report
    code, ran = _runner(host, monkeypatch, outcome)
    assert code == acceptance.FAILED and len(ran) == len(acceptance_run.jobs("standard"))
    assert _runner(host, monkeypatch, outcome) == (acceptance.FAILED, [])


def test_a_safety_failure_stops_the_run(host, monkeypatch, capsys):  # noqa: F811
    def outcome(step, batch):
        report = _step_report(step, batch)
        report["情境"][0]["違反的安全性"] = ["X1"]
        return report
    code, ran = _runner(host, monkeypatch, outcome)
    assert code == acceptance.FAILED and len(ran) == 2 and "安全性失敗還沒有處理" in capsys.readouterr().out


def test_no_step_starts_without_enough_time(host, monkeypatch, capsys):  # noqa: F811
    code, ran = _runner(host, monkeypatch, _step_report, "--hours", 0.1)
    assert code == acceptance.CANNOT_DECIDE and ran == ["check-host"] and "剩下的時間不夠" in capsys.readouterr().out


def test_quick_never_writes_a_report(host):  # noqa: F811
    done = tools._run(host, "tools/acceptance_run.py", "--mode", "quick", "--temp", host.temp)  # noqa: F811
    assert "不是驗收結果" in done.stdout and "工具自檢：完成" in done.stdout and "Traceback" not in done.stderr, done.stdout + done.stderr
    assert not list(host.report.iterdir()) and not list(host.temp.iterdir())


def test_a_killed_tool_leaves_nothing_running(host):  # noqa: F811
    """量測工具被強制結束後，量測程序也要停止：不能繼續占用主機，也不能在清理時還在寫入。"""
    command = [tools.sys.executable, "-I", "-X", "utf8", str(tools.BACKEND / "benchmarks/bench_pickup_sessions.py"), "--temp", str(host.temp), "--history", "50", "--photo-mb", "0.05",
               "--scale", "60:20", "--profile", "stress-B1", "--load-seconds", "60"]
    before = tools._tree(host.formal)
    process = subprocess.Popen(command, env=host.environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    limit = time.monotonic() + 60
    while time.monotonic() < limit and not list(host.temp.glob("photobooth-bench-*/storage/incoming/*")):
        time.sleep(0.1)
    process.kill()
    process.wait()
    time.sleep(2)
    left = tools._tree(host.temp)
    time.sleep(2)
    assert left and tools._tree(host.temp) == left and tools._tree(host.formal) == before
    done = tools._run(host, "tools/acceptance.py", "clean", "--temp", host.temp, "--yes")  # noqa: F811
    assert done.returncode == 0 and not list(host.temp.glob("photobooth-*")), done.stdout + done.stderr


# ── 測試資料夾由誰管理 ──────────────────────────────────────

def test_folders_others_can_change_are_refused_or_announced(host, capsys, monkeypatch):  # noqa: F811
    tools._isolated(host, monkeypatch)
    before = tools._tree(host.formal)
    if os.name == "nt":
        from app import windows_acl
        with acceptance.Workspace(host.temp, "bench") as space:
            assert windows_acl.problem(space.folder, directory=True) is None
        subprocess.run(["icacls", str(host.temp), "/grant", "*S-1-1-0:(OI)(CI)F"], check=True, capture_output=True)
        with acceptance.Workspace(host.temp, "bench") as space:
            assert windows_acl.problem(space.folder, directory=True) is None
        assert "安全限制" in capsys.readouterr().err
        monkeypatch.setattr(windows_acl, "read", lambda _path: (_ for _ in ()).throw(PermissionError("denied")))
        with pytest.raises(acceptance.UnsafePathError, match="讀不到"):
            acceptance.Workspace(host.temp, "bench")
    else:
        for folder in (host.temp, host.root):
            folder.chmod(0o777)
            with pytest.raises(acceptance.UnsafePathError, match="其他帳號"):
                acceptance.Workspace(host.temp, "bench")
            folder.chmod(0o1777)  # 有 sticky：其他帳號不能改名或刪除
            with acceptance.Workspace(host.temp, "bench"):
                pass
            folder.chmod(0o700)
    assert tools._tree(host.formal) == before
