"""彙整一個驗收批次的報告：每一份都要說明有沒有採用、為什麼，不能只略過看不懂的。

當次批次有無效的報告，或還有沒處理的失敗時，不會得到「具備送審條件」。處理過的失敗要重新驗收並得到之後的有效結果，才算修正。
"""

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance  # noqa: E402
import acceptance_evidence as evidence  # noqa: E402
import acceptance_rules as rules  # noqa: E402
from acceptance_batch import NONE, Batch, Entry, Journal, when  # noqa: E402

ACCEPTED = "當次有效正式報告"
# 排除：不是這個批次的結果，只供參考
SIMULATED, OTHER_HOST, OTHER_VERSION, OTHER_SETTINGS, OTHER_ENVIRONMENT, OTHER_BATCH, LEGACY, WRONG_PLACE = (
    "模擬資料", "其他主機的歷史報告", "舊版本或其他版本的歷史報告", "不同的負載設定、照片大小或磁碟", "不同的硬體或執行環境", "同一台主機的其他批次", "舊版報告，沒有主機與批次編號", "執行位置不適用")
# 無效：屬於這個批次，或無法確認不屬於。沒有處理之前不能送審
INCOMPLETE, DAMAGED, MISMATCH, CHANGED, UNREGISTERED, MISSING = "當次資料不完整", "當次報告損壞", "原始樣本與判定不一致", "內容和登記時不同", "沒有登記", "登記過的報告不見了"
INVALID = (INCOMPLETE, DAMAGED, MISMATCH, CHANGED, UNREGISTERED, MISSING)
OPEN, WAITING, FIXED, HISTORY = "目前仍存在", "已處理，等待重新驗收", "重新驗收後已修正", "歷史失敗，這個批次還沒有重新驗收同一項目"
_NAME = re.compile(r"-([0-9a-f]{8}|simulated)-([0-9a-f]{16})\.json")
Key = Tuple[str, str]


class Item(NamedTuple):
    """一份報告，或只剩下登記的報告。"""
    name: str
    kind: str
    reason: str = ""
    id: str = ""
    case: str = ""
    device: str = ""
    order: int = -1
    time: float = 0.0
    rows: Tuple[Dict[str, str], ...] = ()
    keys: FrozenSet[Key] = frozenset()     # 量到的項目與情境
    failed: FrozenSet[Key] = frozenset()   # 其中未通過的
    safety: FrozenSet[str] = frozenset()
    current: bool = False                  # 屬於這個批次

    def after(self, other: "Item") -> bool:
        """同一台裝置看登記的先後：測試機的時間可能被調整過。"""
        if self.device == other.device and self.order >= 0 and other.order >= 0:
            return self.order > other.order
        return self.time > other.time


class Failure(NamedTuple):
    item: Item
    state: str


class Summary:
    def __init__(self, items: List[Item], batch: Batch, journal: Journal) -> None:
        self.items, self.batch, self.handled = items, batch, journal.handled
        self.accepted = [item for item in items if item.kind == ACCEPTED]
        self.failures = [Failure(item, self._state(item)) for item in items if item.kind != SIMULATED and (item.safety or item.current and item.failed)]
        self.invalid = [item for item in items if item.kind in INVALID and item.id not in self.handled]
        self.journal_damaged = f"journal-{journal.damaged}" if journal.damaged and f"journal-{journal.damaged}" not in journal.handled else ""  # 之後又多損壞幾行時，要重新處理
        self.rows = self._rows()
        self.missing = rules.missing(self.rows)

    # ── 失敗有沒有修正 ──────────────────────────────────────

    def _state(self, item: Item) -> str:
        if item.current and item.id not in self.handled:
            return OPEN
        later = [other for other in self.accepted if other.after(item) and not other.safety]
        fixed = item.failed <= {key for other in later for key in other.keys - other.failed} if item.failed \
            else any(other.case == item.case and other.keys and not other.failed for other in later)  # 報告損壞，只知道是哪一個案例
        return FIXED if fixed else WAITING if item.current else HISTORY

    def _rows(self) -> Dict[str, List[Dict[str, str]]]:
        """每一個項目與情境採用最後一次的有效結果；還沒修正的失敗一定留著。"""
        last: Dict[Tuple[str, str, str], Tuple[Item, List[Dict[str, str]]]] = {}
        found: Dict[str, List[Dict[str, str]]] = {}
        for item in self.accepted:
            groups: Dict[Tuple[str, str, str], List[Dict[str, str]]] = {}
            for row in item.rows:  # 一份報告裡同一個項目可能有幾種量測，全部都算
                groups.setdefault((row["編號"], row["情境"], item.case if row["編號"] == "L13" else ""), []).append(row)
            for key, rows in groups.items():
                if key not in last or item.after(last[key][0]):
                    last[key] = (item, rows)
        for (code, *_rest), (item, rows) in last.items():
            found.setdefault(code, []).extend({**row, "案例": item.case} for row in rows if row["判定"] != rules.FAIL)
        for failure in self.failures:
            if failure.state != FIXED:
                for code, name in failure.item.failed:
                    if code in rules.CASES or code in rules.PERFORMANCE:
                        found.setdefault(code, []).append({"編號": code, "情境": name, "判定": rules.FAIL, "說明": failure.state, "案例": failure.item.case})
        return found

    # ── 結論 ────────────────────────────────────────────────

    @property
    def unresolved(self) -> List[Failure]:
        return [failure for failure in self.failures if failure.state != FIXED]

    @property
    def ready(self) -> bool:
        return not (self.invalid or self.journal_damaged or self.unresolved or self.missing)

    def unsafe_ids(self) -> Set[str]:
        """需要專案擁有者同意才能處理的。"""
        return {failure.item.id for failure in self.unresolved if failure.item.safety} | ({self.journal_damaged} - {""})

    def open_ids(self) -> Set[str]:
        return {failure.item.id for failure in self.failures if failure.state == OPEN} | {item.id for item in self.invalid if item.id} | ({self.journal_damaged} - {""})

    def text(self) -> str:
        excluded = [item for item in self.items if item.kind != ACCEPTED and item.kind not in INVALID]
        safety = [failure for failure in self.failures if failure.item.safety]
        plain = [failure for failure in self.failures if not failure.item.safety]
        every = [item for item in self.items if item.kind in INVALID]
        lines = ["驗收批次彙整", f"批次 {self.batch.run[:8]}，受測主機 {self.batch.host[:8]}", "", f"接受的報告：{len(self.accepted)} 份"]
        lines += _listed(f"排除的報告：{len(excluded)} 份（只供參考）", excluded)
        lines += _listed(f"無效的報告：{len(every)} 份，其中 {len(self.invalid)} 份還沒有處理", every, self.handled)
        if self.journal_damaged:
            lines.append(f"  登記紀錄有損壞的行數，無法確認少了哪些報告：{self.journal_damaged}")
        if any(not item.id for item in self.invalid):
            lines.append("  沒有編號的檔案：確認不是驗收報告之後，移出報告資料夾")
        lines += ["", f"安全性失敗：{len(safety)} 份，其中 {sum(failure.state != FIXED for failure in safety)} 份還沒有修正", *map(self._failure, safety)]
        lines += [f"其他未通過：{len(plain)} 份，其中 {sum(failure.state != FIXED for failure in plain)} 份還沒有修正", *map(self._failure, plain)]
        simulated = sum(bool(item.safety) for item in excluded if item.kind == SIMULATED)
        lines += [f"  另有 {simulated} 份模擬資料記有安全性失敗，不列入這台主機的結果"] if simulated else []
        lines += ["", f"尚未完成的必要項目：{len(self.missing)} 項", *(f"  {code} {title}：{status}" for code, title, status in self.missing)]
        lines += ["", "效能情境的進度", *(f"  {line}" for line in rules.progress(self.rows))]
        owner = rules.owner_items()
        lines += ["", f"另外由專案擁有者決定或核准，不在這個結論裡：{'、'.join(owner)}"]
        why = [text for wrong, text in ((self.missing, "還有必要項目沒有完成"), (self.invalid or self.journal_damaged, "有無效的報告還沒有處理"), (self.unresolved, "有失敗還沒有修正")) if wrong]
        lines += ["", f"是否具備送審條件：{'是' if self.ready else '否，' + '；'.join(why)}", "具備送審條件不代表核准正式部署；報告的樣本是不是真的，仍然要由送審的人負責。"]
        return "\n".join(lines) + "\n"

    def _failure(self, failure: Failure) -> str:
        item = failure.item
        what = "、".join(sorted({code for code, _name in item.failed})) or item.case
        return f"  [{failure.state}] {item.id or item.name} {what}" + (f"，違反 {'、'.join(sorted(item.safety))}" if item.safety else "") \
            + (f"，來源：{item.kind}" if item.kind != ACCEPTED else "") + (f"，處理：{self.handled[item.id]}" if item.id in self.handled else "")


def _listed(title: str, items: List[Item], handled: Optional[Dict[str, str]] = None) -> List[str]:
    kinds: Dict[str, List[Item]] = {}
    for item in items:
        kinds.setdefault(item.kind, []).append(item)
    lines = [title]
    for kind, members in kinds.items():
        lines.append(f"  {kind}：{len(members)} 份")
        lines += [f"    {item.id or item.name}" + (f"（{item.reason}）" if item.reason else "") + (f"，已處理：{handled[item.id]}" if handled and item.id in handled else "") for item in members]
    return lines


# ── 一份報告 ────────────────────────────────────────────────

def _tolerant(call: Any, default: Any) -> Any:
    """無效的報告也要盡量找出裡面記錄的安全性失敗。"""
    try:
        return call()
    except (KeyError, TypeError, IndexError, AttributeError, ValueError):
        return default


def _split(outcomes: Iterable[Iterable[str]]) -> Tuple[FrozenSet[Key], FrozenSet[Key]]:
    rows = [(str(code), str(name), status) for code, name, status in outcomes]
    return frozenset((code, name) for code, name, _status in rows), frozenset((code, name) for code, name, status in rows if status == rules.FAIL)


def _classify(path: Path, batch: Batch, journal: Journal) -> Item:
    try:
        body = path.read_bytes()
    except OSError as error:
        body, problem = b"", type(error).__name__
    else:
        problem = ""
    named = _NAME.search(path.name)
    report_id = named[2] if named else ""
    try:
        report = json.loads(body)
        header = report["標頭"]
        report_id = header.get("報告編號") or report_id
        readable = isinstance(header, dict) and isinstance(report_id, str)
    except (ValueError, KeyError, TypeError, AttributeError):
        report, header, readable = {}, {}, False
        problem = problem or "不是完整的報告"
    entry = journal.reports.get(report_id)
    mine = entry is not None and entry.run == batch.run
    safety = frozenset(_tolerant(lambda: {str(rule) for rule in evidence.broken(report)} & rules.SAFETY.keys(), set()) | (set(entry.safety) if entry else set()))
    outcomes = entry.rows if entry else _tolerant(lambda: evidence.outcomes(report), [])
    keys, failed = _split(outcomes)
    item = Item(path.name, DAMAGED, problem, report_id, str(header.get("測試案例編號") or (entry.case if entry else "")).partition("\n")[0][:20], entry.device if entry else str(header.get("執行裝置編號", "")),
                entry.order if entry else -1, when(str(header.get("開始時間") or (entry.time if entry else ""))), (), keys, failed, safety, True)
    if mine and hashlib.sha256(body).hexdigest() != entry.sha:  # type: ignore[union-attr]
        return item._replace(kind=CHANGED if readable else DAMAGED, reason=problem)
    if not readable:
        if not mine and named and named[1] == "simulated":
            return item._replace(kind=SIMULATED, reason="損壞", current=False)
        if not mine and named and named[1] != batch.run[:8]:
            return item._replace(kind=OTHER_BATCH, reason="損壞", current=False)
        return item

    past = item._replace(current=False)
    if header.get("資料來源") == acceptance.ORIGINS[acceptance.SIMULATED] and not mine:
        return past._replace(kind=SIMULATED)
    if "驗收批次" not in header and header.get("工具版本") == "1.0":
        return past._replace(kind=LEGACY)
    run, host = header.get("驗收批次"), header.get("受測主機編號")
    if run and run not in (batch.run, NONE) and not mine:
        if host != batch.host:
            return past._replace(kind=OTHER_HOST)
        return past._replace(kind=OTHER_VERSION if header.get("程式內容雜湊") != batch.about["程式內容雜湊"] else OTHER_SETTINGS if header.get("負載設定雜湊") != batch.about["負載設定雜湊"]
                             else OTHER_ENVIRONMENT if header.get("環境") != batch.about["環境"] and header.get("執行裝置編號") == batch.host else OTHER_BATCH)
    return _current(item, report, batch, entry)


def _current(item: Item, report: Dict[str, Any], batch: Batch, entry: Optional[Entry]) -> Item:
    """屬於這個批次，或缺少資料而無法確認不屬於。"""
    header = report["標頭"]
    missing = acceptance.HEADER.keys() - header.keys()
    if missing or header["驗收批次"] != batch.run:
        return item._replace(kind=INCOMPLETE, reason="標頭缺少欄位" if missing else "沒有批次編號")
    if header["受測主機編號"] != batch.host:  # 批次編號相同但主機不同：不能互相補足
        return item._replace(kind=OTHER_HOST, current=False)
    if header["程式內容雜湊"] != batch.about["程式內容雜湊"]:
        return item._replace(kind=OTHER_VERSION, current=False)
    if header["負載設定雜湊"] != batch.about["負載設定雜湊"]:
        return item._replace(kind=OTHER_SETTINGS, current=False)
    try:
        evidence.check(report)
    except evidence.MismatchError as error:
        return item._replace(kind=MISMATCH, reason=str(error))
    except acceptance.AcceptanceError as error:
        return item._replace(kind=INCOMPLETE, reason=str(error))
    except (KeyError, TypeError, IndexError, AttributeError, ValueError, StopIteration):
        return item._replace(kind=INCOMPLETE, reason="缺少必要的內容")
    formal = header["資料來源"] == acceptance.ORIGINS[acceptance.FORMAL_HOST]
    if formal != (header["執行裝置編號"] == batch.host):
        return item._replace(kind=MISMATCH, reason="資料來源和執行的裝置不符")
    if entry is None:
        return item._replace(kind=UNREGISTERED, reason="找不到這台裝置的登記紀錄（journal）" if not formal else "")
    if formal and header["環境"] != batch.about["環境"]:
        return item._replace(kind=OTHER_ENVIRONMENT, current=False)
    usable = []
    for row in report["項目結果"]:
        if rules.parameters(header, row["編號"]):
            return item._replace(kind=OTHER_SETTINGS, reason=rules.parameters(header, row["編號"]) or "", current=False)
        if rules.applies(row["編號"], header["資料來源"], row["情境"]):
            usable.append(row)
    if report["項目結果"] and not usable:
        return item._replace(kind=WRONG_PLACE)
    return item._replace(kind=ACCEPTED, rows=tuple(usable), reason="" if usable else "沒有可以列入的項目")


def summarize(folder: Path, batch: Batch) -> Summary:
    """讀取報告資料夾裡的每一份報告，再補上登記過、但檔案不見的。"""
    reports = acceptance.real_folder(folder, "報告資料夾")
    journal = batch.journals(reports)
    items = [_classify(path, batch, journal) for path in sorted(reports.glob("*.json"))]
    seen = {item.id for item in items}
    for entry in journal.reports.values():
        if entry.id in seen:
            continue
        lost = Item("", MISSING, entry.case, entry.id, entry.case, entry.device, entry.order, when(entry.time), (), *_split(entry.rows), frozenset(entry.safety), entry.run == batch.run)
        if lost.current:
            items.append(lost)
        elif lost.safety:  # 以前的批次：檔案不在這裡是正常的，但安全性失敗仍然要看得到
            items.append(lost._replace(kind=OTHER_BATCH, reason="只有登記紀錄"))
    return Summary(items, batch, journal)
