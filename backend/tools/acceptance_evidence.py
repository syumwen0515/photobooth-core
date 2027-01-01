"""彙整驗收結果之前，確認報告自己有足夠的證據：欄位、產生的工具、原始樣本，並用相同的規則重新判定。

報告是一般的 JSON，可能不完整或被改過，所以不直接採用裡面寫的「通過」。這只能擋下不完整與前後不一致的報告，不能證明樣本是真的。
"""

import sys
from pathlib import Path
from typing import Any, Dict, List, NoReturn, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
import acceptance  # noqa: E402
import acceptance_rules as rules  # noqa: E402

Judged = List[Tuple[str, str, str]]  # (編號, 情境, 判定)


class MismatchError(acceptance.ReportError):
    """報告寫的判定、次數或分類，和它自己的樣本或紀錄不符。"""


def _refuse(reason: str) -> NoReturn:
    raise MismatchError(reason)


def _performance(report: Dict[str, Any], codes: Set[str]) -> Judged:
    import bench_report
    import load_plan
    allowed = {"P13"} if report["標頭"]["工具"] == "bench_pickup" else rules.PERFORMANCE.keys() - {"P13"}
    if not codes <= allowed:
        _refuse("這個工具不能判定報告裡的項目")
    judged: Judged = []
    for part in report["情境"]:
        name = part["名稱"].rpartition("；")[2]
        samples, counts = part["原始樣本（毫秒）"], part["次數"]
        case = None if name == load_plan.ALONE else load_plan.scenario(load_plan.read(), name)
        if part["分類"] != (case.kind if case else "A"):
            _refuse("情境的分類和負載設定不同")
        for kind, count in counts.items():  # 成功與逾時都有一個樣本
            if count.get("成功", 0) + count.get("逾時", 0) != len(samples.get(kind, [])):
                _refuse("樣本數和次數不同")
        measured = bench_report.Measured(part["名稱"], part["分類"], case is not None, samples, counts, part["違反的安全性"], bool(part["中途停止"]),
                                         part["資源變化"], part["不屬於單一操作的錯誤"], load_plan.operations_of(case) if case else ())
        judged += [(row["編號"], row["情境"], row["判定"]) for row in bench_report.judge(measured, [code for code in rules.PERFORMANCE if code in codes])]
    return judged


def _download(report: Dict[str, Any], _codes: Set[str]) -> Judged:
    import bench_download
    route = next(name for name, title in bench_download.ROUTES.items() if title == report["路徑"])
    for step in report["下載"]:
        for kind in (step["縮圖"], step["原圖"]):
            if any(len(kind[name]) != kind["次數"][bench_download.OK] for name in ("連線毫秒", "首位元組毫秒", "完整下載毫秒")):
                _refuse("樣本數和次數不同")
    rows = bench_download.results(route, report["下載"], report.get("中斷觀察"), len(report["違反的安全性"]))
    if not report["項目結果"] and not report["違反的安全性"]:
        return []  # 現場網路，或確認拒絕的量測：沒有可以列入的項目
    return [(row["編號"], row["情境"], row["判定"]) for row in rows]


def _state(report: Dict[str, Any], _codes: Set[str]) -> Judged:
    (row,), answers = report["項目結果"], report["分項"]
    words = {"是": True, "否": False, "符合": True, "不符合": False}
    executed, controlled = (words.get(answers[name]) for name in ("測試是否正確執行", "安全控制是否符合要求"))
    if report["問題"] and controlled:
        _refuse("列出了問題，卻回答安全控制符合")
    result = rules.judge_case(row["編號"], executed, controlled, broken(report))
    return [(_case(report), rules.COMPARED, result.status)]


def _host(report: Dict[str, Any], _codes: Set[str]) -> Judged:
    import check_host
    found = [check_host.Finding(row["編號"], row["項目"], row["結果"], row["說明"]) for row in report["檢查"]]
    return [(row["編號"], row["情境"], row["判定"]) for row in check_host.verdicts(found)]


def _photos(report: Dict[str, Any], _codes: Set[str]) -> Judged:
    return [(_case(report), rules.SENT, rules.UNDECIDED)]


def _manual(report: Dict[str, Any], _codes: Set[str]) -> Judged:
    words, answers, code = {"是": True, "否": False, "符合": True, "不符合": False}, report["分項"], _case(report)
    if not rules.recordable(code):
        _refuse("這個項目不能用人工紀錄")
    return [(code, rules.MANUAL, rules.judge_case(code, words[answers["測試是否正確執行"]], words[answers["安全控制是否符合要求"]]).status)]


def _case(report: Dict[str, Any]) -> str:
    return report["標頭"]["測試案例編號"].partition("-")[0]


def broken(report: Dict[str, Any]) -> Set[str]:
    """報告裡記錄的安全性失敗。"""
    return {*report.get("違反的安全性", []), *(rule for part in report.get("情境", []) for rule in part["違反的安全性"]),
            *(problem["規則"] for problem in report.get("問題", []) if problem["規則"] in rules.SAFETY)}


def check(report: Dict[str, Any]) -> Set[str]:
    """證據不足或判定不一致時拋出 ReportError；回傳報告裡違反的安全性。"""
    tool = report["標頭"]["工具"]
    judges = {"bench_pickup": ("bench_report", _performance), "bench_pickup_sessions": ("bench_report", _performance), "bench_download": ("bench_download", _download),
              "pickup_state": ("pickup_state", _state), "check_host": ("check_host", _host), "make_test_photos": ("make_test_photos", _photos),
              "manual_record": ("acceptance_batch", _manual)}
    if tool not in judges:
        raise acceptance.ReportError("不是驗收工具的報告")
    module, judge = judges[tool]
    acceptance.admit(report, {"標頭": acceptance.HEADER, **__import__(module).SCHEMA})
    missing = acceptance.HEADER.keys() - report["標頭"].keys()
    if missing:
        raise acceptance.ReportError("標頭缺少欄位")
    written = sorted((row["編號"], row["情境"], row["判定"]) for row in report["項目結果"])
    if written != sorted(judge(report, {code for code, _name, _status in written})):
        _refuse("報告寫的判定和它的樣本或紀錄不符")
    return broken(report)


REFUSED = "應該拒絕的取件碼"


def outcomes(report: Dict[str, Any]) -> Judged:
    """這份報告量到的項目、情境與判定，用來核對失敗之後有沒有重新驗收同一件事。

    確認「應該拒絕的取件碼」時，通過不會產生項目結果，所以另外用一個名稱記下來。
    """
    if report["標頭"].get("工具") == "bench_download":
        name = f"{REFUSED}；{report.get('路徑', '')}"  # 不同路徑不能互相代替
        counts = [step[kind]["次數"] for step in report.get("下載", []) for kind in ("縮圖", "原圖")]
        if report.get("違反的安全性"):
            return [("L11", name, rules.FAIL)]
        if counts and all(count["預期的拒絕"] and not count["非預期錯誤"] + count["逾時"] + count["成功"] for count in counts):
            return [("L11", name, rules.PASS)]
    return [(row["編號"], row["情境"], row["判定"]) for row in report.get("項目結果", [])]
