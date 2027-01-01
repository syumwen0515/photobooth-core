"""驗收的判定規則。數字與分類只寫在 acceptance_rules.json，工具、docs/acceptance.md 與驗收報告都由這裡取得。"""

import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Set

RULES: Dict[str, Any] = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
FAIL, NOT_RUN, FEW, PASS, MEASURED, LIMIT, UNDECIDED, WAITING = RULES["statuses"]
SAFETY: Dict[str, str] = RULES["safety"]
PERFORMANCE: Dict[str, Dict[str, Any]] = {rule["id"]: rule for rule in RULES["performance"]}
EXTERNAL_CASES = ("L11", "L12", "L13")
COMPARED = "狀態比對"  # pickup_state.py 的結果
SENT = "傳送照片"      # make_test_photos.py 的結果
SAME_DISK = "和正式 storage 同一個磁碟區"
CASES: Dict[str, Dict[str, Any]] = {case["id"]: case for case in RULES["cases"]}


def percentile(values: Sequence[float], percent: int) -> float:
    """最近秩百分位數；樣本少時高百分位數就是最大值。"""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * percent / 100) - 1)]


class Verdict(NamedTuple):
    status: str
    reason: str


def judge(rule: Dict[str, Any], samples: Optional[Sequence[float]], *, safety: Iterable[str] = (), errors: int = 0, stopped: bool = False) -> Verdict:
    """效能項目的判定，順序固定：安全性失敗、非預期錯誤、沒有結果、樣本不足、門檻。

    safety 是違反的 X1 到 X5；errors 包含逾時；stopped 代表量測中途停止，不論數字多好都不算通過。
    """
    broken = sorted(set(safety))
    if broken:
        return Verdict(FAIL, "違反 " + "、".join(f"{code} {SAFETY[code]}" for code in broken))
    if errors:
        return Verdict(FAIL, f"有 {errors} 次非預期的錯誤或逾時")
    if not samples:
        return Verdict(NOT_RUN, "沒有量測結果")
    if len(samples) < rule["min_samples"]:
        return Verdict(FEW, f"{len(samples)} 個樣本，至少要 {rule['min_samples']} 個")
    limit = rule["limit_ms"]
    value = max(samples) if rule["statistic"] == "最大" else percentile(samples, 95)
    if limit is not None and value >= limit:
        return Verdict(FAIL, f"{rule['statistic']} {value:.1f} ms，門檻是小於 {limit} ms")
    if stopped:
        return Verdict(FEW, "量測中途停止，不能算通過")
    if limit is None:
        return Verdict(MEASURED, "沒有核定的門檻，由專案擁有者評估")
    return Verdict(PASS, f"{rule['statistic']} {value:.1f} ms，門檻是小於 {limit} ms")


class CaseResult(NamedTuple):
    """非效能項目分成四個問題，不能用其中一個代替另一個。"""
    executed: Optional[bool]    # A 測試是否正確執行；None 代表還沒有執行
    controlled: Optional[bool]  # B 安全控制是否符合要求；None 代表無法判定
    limit: Optional[str]        # C 已知的架構限制
    accepted: Optional[str]     # D 專案擁有者是否已接受剩餘風險
    status: str

    def rows(self) -> Dict[str, str]:
        def words(value: Optional[bool], yes: str, no: str, unknown: str) -> str:
            return unknown if value is None else yes if value else no
        return {"測試是否正確執行": words(self.executed, "是", "否", "尚未執行"), "安全控制是否符合要求": words(self.controlled, "符合", "不符合", "無法判定"),
                "已知的架構限制": self.limit or "無", "剩餘風險是否已接受": self.accepted or "不適用"}


def judge_case(case_id: str, executed: Optional[bool], controlled: Optional[bool], safety: Iterable[str] = ()) -> CaseResult:
    """已知限制的項目最好的結果是「已重現已知限制」：即使沒有觀察到問題，也不能證明安全控制有效。

    safety 是觀察到的 X1 到 X5；不屬於這個已知限制的，一律未通過，不論測試步驟有沒有完成。
    """
    case = CASES[case_id]
    limit = case.get("known_limit")
    if executed is None:
        status = WAITING if case["class"] in ("decision", "approval") else NOT_RUN
    elif set(safety) - set(case.get("limit_rules", ())):
        status = FAIL
    elif not executed:
        status = UNDECIDED
    elif limit:
        status = LIMIT if controlled is False else UNDECIDED
    elif controlled is None:
        status = UNDECIDED
    else:
        status = PASS if controlled else FAIL
    return CaseResult(executed, controlled, limit, case.get("accepted"), status)


# ── 結果彙整與文件 ──────────────────────────────────────────

def allowed_at(code: str, origin: str) -> bool:
    """這個案例能不能在那裡執行：只能在測試機做的破壞性案例，不接受正式主機的結果。效能項目只看正式主機。"""
    import acceptance
    level = CASES[code]["level"] if code in CASES else "正"
    return {acceptance.ORIGINS[acceptance.FORMAL_HOST]: "正" in level, acceptance.ORIGINS[acceptance.TEST_MACHINE]: "測" in level or "設" in level}.get(origin, True)


def _applies(code: str, origin: str, situation: str = "") -> bool:
    import acceptance
    if origin == acceptance.ORIGINS[acceptance.EXTERNAL]:  # 量測的裝置不是主機，但受測的是正式主機：只有外部取件的項目可以這樣量
        return code in EXTERNAL_CASES
    if origin == acceptance.ORIGINS[acceptance.FORMAL_HOST]:
        return allowed_at(code, origin) and (code not in EXTERNAL_CASES or code == "L13" and situation == COMPARED)  # 在主機自己上面量，走的不是客人的網路
    return origin == acceptance.ORIGINS[acceptance.TEST_MACHINE] and code in CASES and "測" in CASES[code]["level"]


def _same_batch(header: Dict[str, Any], code: str) -> Optional[str]:
    """報告和現在的程式不是同一批時，說明哪裡不同；相同時 None。"""
    import acceptance
    import load_plan
    if header["程式內容雜湊"] != acceptance.code_digest():  # 服務、工具、判定規則與預設的負載設定都在裡面
        return "程式內容或判定規則不同"
    if code in PERFORMANCE:
        if header["負載設定雜湊"] != acceptance.settings_digest():
            return "使用了另一份負載設定"
        if header["負載參數"]["每張新照片 MB"] != load_plan.read()["photo_mb"]:
            return "照片大小不同"
        if header["資料來源"] == acceptance.ORIGINS[acceptance.FORMAL_HOST] and header["負載參數"].get("測試磁碟") != SAME_DISK:
            return "沒有確認是正式 storage 的磁碟"
    return None


def collect(folder: Optional[Path]) -> Dict[str, List[Dict[str, str]]]:
    """報告裡的項目結果。模擬資料不列入；只能在正式主機驗收的項目，測試機的結果也不列入。

    不同版本、規則或負載參數的結果不能合在一起說通過：和現在的程式不同的只供參考，不列入。報告寫的判定不直接採用，
    由 acceptance_evidence 依裡面的樣本與紀錄重新判定，不同就不列入。違反安全性的結果不論在哪裡量到都列入。
    """
    import acceptance
    import acceptance_evidence
    found: Dict[str, List[Dict[str, str]]] = {}
    for path in sorted(folder.glob("*.json")) if folder else ():
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            origin = report["標頭"]["資料來源"]
            if origin == acceptance.ORIGINS[acceptance.SIMULATED]:
                continue
            unsafe = acceptance_evidence.check(report)
            for row in report["項目結果"]:
                if different := _same_batch(report["標頭"], row["編號"]):
                    print(f"⚠ 只供參考，沒有列入：{path.name} 的 {row['編號']}（{different}）", file=sys.stderr)
                    continue
                if _applies(row["編號"], origin, row["情境"]) or unsafe and row["判定"] == FAIL:
                    found.setdefault(row["編號"], []).append({**row, "案例": report["標頭"]["測試案例編號"]})
        except acceptance.AcceptanceError as error:
            print(f"⚠ 沒有列入：{path.name}（{error}）", file=sys.stderr)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            print(f"⚠ 看不懂的報告，沒有列入：{path.name}", file=sys.stderr)
    for code, rows in found.items():  # 傳送照片只是案例的一個步驟，有比對的結果之後就看比對
        found[code] = [row for row in rows if row["情境"] != SENT] or rows
    return found


_ORDER = (FAIL, UNDECIDED, WAITING, FEW, NOT_RUN, LIMIT, MEASURED, PASS)


def _result(rows: List[Dict[str, str]], default: str = NOT_RUN) -> str:
    return min((row["判定"] for row in rows), key=_ORDER.index) if rows else default


def _performance(rows: List[Dict[str, str]], needed: Sequence[str]) -> str:
    """是否完成只看必要的情境（單獨執行與 A 類負載）。B 類的效能另外列出，但任何情境的安全性失敗或非預期錯誤都是未通過。"""
    main, others = [row for row in rows if row["情境"] in needed], [row for row in rows if row["情境"] not in needed]
    if any(row["判定"] == FAIL for row in rows):
        return FAIL
    missing = set(needed) - {row["情境"] for row in main}
    status = _result(main)
    if missing and (main or others) and status in (PASS, MEASURED, NOT_RUN):
        status = f"{FEW}：還缺 {len(missing)} 種情境"
    return status + (f"（其他情境：{_result(others)}）" if others else "")


def _recovered(rows: List[Dict[str, str]]) -> str:
    """L13 要兩份報告：外部裝置量到的恢復，以及主機上的狀態比對。案例編號（含第幾次執行）相同的才是同一次中斷。"""
    worst = _result(rows)
    if worst not in (PASS, MEASURED):
        return worst
    runs: Dict[str, Set[bool]] = {}
    for row in rows:
        runs.setdefault(row["案例"], set()).add(row["情境"] == COMPARED)
    return PASS if all(parts == {True, False} for parts in runs.values()) else f"{UNDECIDED}：外部恢復與狀態比對沒有成對"


def markdown(reports: Optional[Path] = None) -> str:
    """docs/acceptance.md 裡由程式產生的表格。"""
    import load_plan
    found = collect(reports)
    needed = load_plan.required_scenarios()
    lines = ["| 編號 | 項目 | 門檻 | 最少樣本 | 結果 |", "| --- | --- | --- | --- | --- |"]
    for rule in PERFORMANCE.values():
        limit = f"{rule['statistic']} < {rule['limit_ms']:,} ms" if rule["limit_ms"] else "沒有核定，只記錄"
        lines.append(f"| {rule['id']} | {rule['title']} | {limit} | {rule['min_samples']:,} | {_performance(found.get(rule['id'], []), needed[rule['id']])} |")
    for code, title in RULES["classes"].items():
        cases = [case for case in CASES.values() if case["class"] == code]
        lines += ["", f"**{title}**", "", "| 編號 | 情境與操作 | 通過條件 | 執行位置 | 結果 |", "| --- | --- | --- | --- | --- |"]
        for case in cases:
            passes = case["passes"] + (f"。限制：{case['known_limit']}。{case['accepted']}" if "known_limit" in case else "") \
                + (f"。需要：{case['needs']}" if "needs" in case else "")
            default = WAITING if code in ("decision", "approval") else NOT_RUN
            lines.append(f"| {case['id']} | {case['title']} | {passes} | {case['level']} | {_recovered(found[case['id']]) if case['id'] == 'L13' and found.get('L13') else _result(found.get(case['id'], []), default=default)} |")
    return "\n".join(lines) + "\n"
