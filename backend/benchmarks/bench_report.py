"""效能量測的報告：依 acceptance_rules.json 判定每一個 P 項目，並保留原始樣本。"""

import argparse
from typing import Any, Dict, Iterable, List, NamedTuple, Sequence

import acceptance
import acceptance_rules as rules
import load_plan


class Measured(NamedTuple):
    """一個情境的量測：單獨執行，或一種負載。"""
    name: str                          # 情境名稱，和 load_plan.required_scenarios() 相同
    kind: str                          # A 或 B：B 超過門檻時只記錄，由專案擁有者評估
    load: bool
    samples: Dict[str, List[float]]
    counts: Dict[str, Dict[str, int]]  # 每一種操作的成功、預期的拒絕、非預期錯誤與逾時
    safety: List[str]
    stopped: bool
    resources: List[Dict[str, Any]]
    failures: int = 0                  # 不屬於任何一種操作的錯誤，例如量測程序自己中斷
    required: Sequence[str] = ()       # 這種負載一定要有結果的操作


def alone(scale: load_plan.Scale, result: Dict[str, Any]) -> Measured:
    samples = {name: values for name, values in result["原始樣本"].items() if isinstance(values, list)}
    return Measured(load_plan.scenario_name(scale, load_plan.ALONE), "A", False, samples, {}, result.get("安全性", []),
                    "停止" in result, [], len(result.get("錯誤", [])))


def loaded(scale: load_plan.Scale, case: load_plan.Scenario, result: Dict[str, Any]) -> Measured:
    return Measured(load_plan.scenario_name(scale, case.name), case.kind, True, result["原始樣本"], result.get("次數", {}), result.get("安全性", []),
                    "停止" in result, result.get("資源", []), len(result.get("錯誤", [])), load_plan.operations_of(case))


def _wrong(count: Dict[str, int]) -> int:
    return count.get("非預期錯誤", 0) + count.get("逾時", 0)


def judge(measured: Measured, codes: Iterable[str]) -> List[Dict[str, str]]:
    """先看全部操作的錯誤：沒有對應到任何 P 項目的操作（例如取正在停用的照片）出錯時，整個情境都是未通過。"""
    rows = []
    mapped = {name for rule in rules.PERFORMANCE.values() for name in rule["load"]}
    failures = measured.failures + sum(_wrong(count) for name, count in measured.counts.items() if name not in mapped)
    for code in codes:
        rule = rules.PERFORMANCE[code]
        metrics = [name for name in rule["load" if measured.load else "alone"]
                   if name in measured.samples or name in measured.counts or name in measured.required or not measured.load]
        if not metrics:
            if not (measured.safety or failures):
                continue  # 這種負載沒有這個操作
            metrics = [""]
        for metric in metrics:
            errors = _wrong(measured.counts.get(metric, {})) + failures
            samples = measured.samples.get(metric, [])
            verdict = rules.judge(rule, samples, safety=measured.safety, errors=errors, stopped=measured.stopped)
            if measured.kind == "B" and not measured.safety and not errors and samples:  # 極端壓力：效能只記錄，安全性與錯誤照樣判定
                over = rules.judge(rule, samples)
                verdict = rules.judge({**rule, "limit_ms": None}, samples, stopped=measured.stopped)
                if over.status == rules.FAIL:
                    verdict = verdict._replace(reason=f"超過一般營運的門檻，需要分析：{over.reason}")
            rows.append({"編號": code, "情境": measured.name, "判定": verdict.status, "說明": f"{metric}：{verdict.reason}" if metric else verdict.reason})
    for name in measured.required:
        if name not in mapped and not measured.counts.get(name):
            rows += [{"編號": code, "情境": measured.name, "判定": rules.NOT_RUN, "說明": f"{name}：沒有執行"} for code in codes if code == "P10"]
    return rows


_COUNT = {name: acceptance.number for name in ("成功", "預期的拒絕", "非預期錯誤", "逾時")}
_SUMMARY = {name: acceptance.number for name in ("樣本", "P50", "P95", "P99", "最大")}
_RESOURCES = {name: acceptance.number for name in (
    "秒", "服務（含量測程式）MB", "實體記憶體 MB", "可用記憶體 MB", "系統記憶體使用率 %", "已承諾記憶體 MB", "承諾上限 MB", "分頁檔大小 MB", "分頁檔使用 MB",
    "磁碟寫入毫秒", "磁碟讀取毫秒", "磁碟可用 GB")}
_NAME = acceptance.Text(60)
SCHEMA = {
    "主機": {"處理器": acceptance.Text(100), "邏輯核心": acceptance.number, "實體記憶體 MB": acceptance.number},
    "情境": [{
        "名稱": _NAME, "分類": acceptance.OneOf("A", "B"), "中途停止": acceptance.number, "違反的安全性": [acceptance.OneOf(*rules.SAFETY)],
        "不屬於單一操作的錯誤": acceptance.number, "次數": acceptance.Each(_NAME, _COUNT), "摘要（毫秒）": acceptance.Each(_NAME, _SUMMARY),
        "原始樣本（毫秒）": acceptance.Each(_NAME, [acceptance.number]), "資源變化": [_RESOURCES],
    }],
    "項目結果": [{"編號": acceptance.OneOf(*rules.PERFORMANCE), "情境": acceptance.Text(100), "判定": acceptance.OneOf(*rules.RULES["statuses"]), "說明": acceptance.Text(200)}],
}


def _change(resources: List[Dict[str, Any]], name: str) -> str:
    values = [row[name] for row in resources if row.get(name) is not None]
    return f"{name} {values[0]:,} 到 {values[-1]:,}，最高 {max(values):,}" if values else f"{name} 讀不到"


def save(report: acceptance.Report, args: argparse.Namespace, measured: Sequence[Measured], codes: Sequence[str]) -> int:
    """寫出報告；回傳結束代碼。"""
    import acceptance_host
    from bench_pickup import summary
    rows = [row for one in measured for row in judge(one, codes)]
    lines = []
    content = {"主機": {"處理器": acceptance_host.cpu_model() or "讀不到", "邏輯核心": acceptance_host.os.cpu_count(),
                        "實體記憶體 MB": acceptance_host.memory().get("實體記憶體 MB")}, "情境": [], "項目結果": rows}
    for one in measured:
        summaries = {name: summary(values) for name, values in one.samples.items() if values}
        content["情境"].append({
            "名稱": one.name, "分類": one.kind, "中途停止": one.stopped, "違反的安全性": one.safety, "不屬於單一操作的錯誤": one.failures, "次數": one.counts,
            "摘要（毫秒）": summaries, "原始樣本（毫秒）": {name: [round(value, 3) for value in values] for name, values in one.samples.items()}, "資源變化": one.resources})
        lines += [f"── {one.name}（{one.kind} 類）", *(
            f"{name}：" + "，".join(f"{key} {value:,}" for key, value in values.items()) for name, values in summaries.items())]
        lines += [f"{name}：" + "，".join(f"{key} {value:,}" for key, value in values.items()) for name, values in one.counts.items()]
        if one.resources:
            lines += [_change(one.resources, name) for name in ("服務（含量測程式）MB", "可用記憶體 MB", "系統記憶體使用率 %", "分頁檔使用 MB", "磁碟寫入毫秒", "磁碟可用 GB")]
    lines += ["── 判定", *(f"{row['編號']} {row['判定']}：{row['情境']}；{row['說明']}" for row in rows)]
    print("\n".join(lines[lines.index("── 判定"):]))
    for path in report.save(args.report, content, SCHEMA, lines, formal=args.formal_storage):
        print(f"報告：{path}")
    return exit_code(measured, rows)


def exit_code(measured: Sequence[Measured], rows: List[Dict[str, str]]) -> int:
    """樣本不足或尚未執行不是通過，所以不是 0。"""
    found = {row["判定"] for row in rows}
    if rules.FAIL in found:
        return acceptance.FAILED
    if any(one.stopped for one in measured):
        return acceptance.NO_SPACE
    return 0 if found and found <= {rules.PASS, rules.MEASURED} else acceptance.CANNOT_DECIDE
