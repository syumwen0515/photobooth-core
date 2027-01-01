"""驗收的判定規則。數字與分類只寫在 acceptance_rules.json，工具、docs/acceptance.md 與驗收報告都由這裡取得。"""

import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

RULES: Dict[str, Any] = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
FAIL, NOT_RUN, FEW, PASS, MEASURED, LIMIT, UNDECIDED, WAITING = RULES["statuses"]
SAFETY: Dict[str, str] = RULES["safety"]
PERFORMANCE: Dict[str, Dict[str, Any]] = {rule["id"]: rule for rule in RULES["performance"]}
EXTERNAL_CASES = ("L11", "L12", "L13")
PROVES, REVIEWED, NEVER = "可以解除失敗", "要由專案擁有者評估後才能解除", "不能解除失敗"
# 失敗處理之後重新驗收得到的判定，能不能證明已經修正。只有「通過」符合原本的驗收條件；沒有核定門檻的觀察結果不能自動解除
CLOSING: Dict[str, str] = {status: PROVES if status == PASS else REVIEWED if status in (MEASURED, LIMIT) else NEVER for status in RULES["statuses"]}
COMPARED = "狀態比對"  # pickup_state.py 的結果
SENT = "傳送照片"      # make_test_photos.py 的結果
MANUAL = "人工紀錄"    # acceptance_batch.py record 的結果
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
    """這個案例能不能在那裡執行：只能在測試機做的破壞性案例，不接受正式主機的結果。效能項目只看正式主機。

    只寫「設」或「人」的案例（例如 LINE 的查詢）沒有限定主機，正式主機與測試機都可以。
    """
    import acceptance
    level = CASES[code]["level"] if code in CASES else "正"
    anywhere = "正" not in level and "測" not in level
    return {acceptance.ORIGINS[acceptance.FORMAL_HOST]: "正" in level or anywhere, acceptance.ORIGINS[acceptance.TEST_MACHINE]: "測" in level or "設" in level or anywhere}.get(origin, True)


def applies(code: str, origin: str, situation: str = "") -> bool:
    """這一列結果能不能列入。每台主機都要自己完成「正」的項目：測試機的結果不能代替，只有沒有「正」的項目才看測試機。"""
    import acceptance
    if origin == acceptance.ORIGINS[acceptance.EXTERNAL]:  # 量測的裝置不是主機，但受測的是正式主機：只有外部取件的項目可以這樣量
        return code in EXTERNAL_CASES
    if origin == acceptance.ORIGINS[acceptance.FORMAL_HOST]:
        return allowed_at(code, origin) and (code not in EXTERNAL_CASES or code == "L13" and situation == COMPARED)  # 在主機自己上面量，走的不是客人的網路
    return origin == acceptance.ORIGINS[acceptance.TEST_MACHINE] and code in CASES and "正" not in CASES[code]["level"]


def parameters(header: Dict[str, Any], code: str) -> Optional[str]:
    """量測的參數不能代表正式主機時說明原因；可以時 None。程式、設定與主機由批次核對。"""
    import acceptance
    import load_plan
    if code in PERFORMANCE:
        if header["負載參數"]["每張新照片 MB"] != load_plan.read()["photo_mb"]:
            return "照片大小不同"
        if header["資料來源"] == acceptance.ORIGINS[acceptance.FORMAL_HOST] and header["負載參數"].get("測試磁碟") != SAME_DISK:
            return "沒有確認是正式 storage 的磁碟"
    return None


def recordable(code: str) -> bool:
    """可以用人工紀錄的項目：沒有工具能量測或比對的。環境檢查的人工紀錄只是補上「需要人工確認」的部分。"""
    return code in CASES and "snapshot" not in CASES[code] and CASES[code]["class"] in ("required", "manual", "scope", "optional") and code not in EXTERNAL_CASES


_ORDER = (FAIL, UNDECIDED, WAITING, FEW, NOT_RUN, LIMIT, MEASURED, PASS)


def worst(statuses: Iterable[str], default: str = NOT_RUN) -> str:
    return min(statuses, key=_ORDER.index, default=default)


def _result(rows: List[Dict[str, str]], default: str = NOT_RUN) -> str:
    return worst((row["判定"] for row in rows), default)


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
    if any(row["判定"] == FAIL for row in rows):
        return FAIL
    runs: Dict[str, Dict[bool, str]] = {}
    for row in rows:
        runs.setdefault(row["案例"], {})[row["情境"] == COMPARED] = row["判定"]
    if any(set(parts) == {True, False} and set(parts.values()) <= {PASS, MEASURED} for parts in runs.values()):
        return PASS
    worst = _result(rows)
    return worst if worst not in (PASS, MEASURED) else f"{UNDECIDED}：外部恢復與狀態比對沒有成對"


def _checked(rows: List[Dict[str, str]]) -> str:
    """環境檢查：工具留下「需要人工確認」時，另外要有人工紀錄；人工紀錄不能代替工具的檢查。"""
    tool, manual = [row for row in rows if row["情境"] != MANUAL], [row for row in rows if row["情境"] == MANUAL]
    status = FAIL if any(row["判定"] == FAIL for row in rows) else _result(tool)
    return PASS if status == WAITING and manual and _result(manual) == PASS else status


def status_of(code: str, rows: List[Dict[str, str]], needed: Dict[str, List[str]]) -> str:
    """一個項目目前的結果；rows 是已經採用的。"""
    if code in PERFORMANCE:
        return _performance(rows, needed[code])
    rows = [row for row in rows if row["情境"] != SENT] or rows  # 傳送照片只是案例的一個步驟，有比對的結果之後就看比對
    if code == "L13" and rows:
        return _recovered(rows)
    if code.startswith("E"):
        return _checked(rows)
    return _result(rows, default=WAITING if CASES[code]["class"] in ("decision", "approval") else NOT_RUN)


_DONE = {"required": (PASS,), "manual": (PASS,), "scope": (PASS,), "known-limit": (LIMIT,), "observe": (MEASURED, PASS)}


def missing(found: Dict[str, List[Dict[str, str]]]) -> List[Tuple[str, str, str]]:
    """這台主機還沒完成的必要項目：（編號, 名稱, 目前的結果）。效能項目要 Standard 的全部情境都有結果；Full 由代表主機完成，在這裡是 F1 的人工確認。"""
    import load_plan
    needed = load_plan.required_scenarios()
    rows = [(code, rule["title"], status_of(code, found.get(code, []), needed)) for code, rule in PERFORMANCE.items()]
    left = [(code, title, status) for code, title, status in rows if status.partition("（")[0] not in (PASS, MEASURED)]
    for code, case in CASES.items():
        if case["class"] in _DONE and (status := status_of(code, found.get(code, []), needed)) not in _DONE[case["class"]]:
            left.append((code, case["title"], status))
    return left


def owner_items() -> List[str]:
    return [code for code, case in CASES.items() if case["class"] not in _DONE]


def finished(found: Dict[str, List[Dict[str, str]]], codes: Iterable[str], scenario: str) -> bool:
    """這個情境的每一個項目都有完整的結果。"""
    def status(code: str) -> str:
        return _result([row for row in found.get(code, []) if row["情境"] == scenario])
    return all(status(code) in (PASS, MEASURED) for code in codes)


class Scope(NamedTuple):
    """核定的適用範圍，分開回答，不能用其中一個代替另一個。"""
    standard: Tuple[int, int]    # 這台主機完成的 Standard 情境, 全部
    full: Tuple[int, int]        # 這台主機完成的 Full 情境（含 Standard）, 全部
    environment: bool            # 環境檢查全部完成
    representative: str          # F1：代表主機的 Full，人工確認
    hardware: str                # F2：和代表主機的硬體差異，人工確認

    @property
    def standard_done(self) -> bool:
        return self.environment and self.standard[0] == self.standard[1]

    @property
    def full_done(self) -> bool:
        return self.environment and self.full[0] == self.full[1]


def scope(found: Dict[str, List[Dict[str, str]]]) -> Scope:
    import load_plan
    steps = load_plan.steps(load_plan.read())
    done = {step.name for step in steps if finished(found, step.codes, step.scenario)}
    standard = [step for step in steps if step.standard]
    return Scope((sum(step.name in done for step in standard), len(standard)), (len(done), len(steps)),
                 all(status_of(code, found.get(code, []), {}) == PASS for code in CASES if code.startswith("E")), *(status_of(code, found.get(code, []), {}) for code in ("F1", "F2")))


def markdown(found: Optional[Dict[str, List[Dict[str, str]]]] = None) -> str:
    """docs/acceptance.md 裡由程式產生的表格。found 是彙整之後採用的結果。"""
    import load_plan
    found = found or {}
    needed = load_plan.required_scenarios()
    lines = ["| 編號 | 項目 | 門檻 | 最少樣本 | 結果 |", "| --- | --- | --- | --- | --- |"]
    for rule in PERFORMANCE.values():
        limit = f"{rule['statistic']} < {rule['limit_ms']:,} ms" if rule["limit_ms"] else "沒有核定，只記錄"
        lines.append(f"| {rule['id']} | {rule['title']} | {limit} | {rule['min_samples']:,} | {status_of(rule['id'], found.get(rule['id'], []), needed)} |")
    for code, title in RULES["classes"].items():
        cases = [case for case in CASES.values() if case["class"] == code]
        lines += ["", f"**{title}**", "", "| 編號 | 情境與操作 | 通過條件 | 執行位置 | 結果 |", "| --- | --- | --- | --- | --- |"]
        for case in cases:
            passes = case["passes"] + (f"。限制：{case['known_limit']}。{case['accepted']}" if "known_limit" in case else "") \
                + (f"。需要：{case['needs']}" if "needs" in case else "")
            lines.append(f"| {case['id']} | {case['title']} | {passes} | {case['level']} | {status_of(case['id'], found.get(case['id'], []), needed)} |")
    return "\n".join(lines) + "\n"
