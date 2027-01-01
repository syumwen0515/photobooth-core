"""彙整一個驗收批次的報告：每一份都要說明有沒有採用、為什麼，不能只略過看不懂的。

當次批次有無效的報告，或還有沒處理的失敗時，不會得到「具備送審條件」。
失敗要依序登記處理、重新驗收，並得到完整的通過結果，才算修正；處理之前的成功只供參考。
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
from acceptance_batch import NONE, Batch, Entry, Handling, Journal  # noqa: E402

ACCEPTED = "當次有效正式報告"
# 排除：不是這個批次的結果，只供參考
SIMULATED, OTHER_HOST, OTHER_VERSION, OTHER_SETTINGS, OTHER_ENVIRONMENT, OTHER_BATCH, LEGACY, WRONG_PLACE = (
    "模擬資料", "其他主機的歷史報告", "舊版本或其他版本的歷史報告", "不同的負載設定、照片大小或磁碟", "不同的硬體或執行環境", "同一台主機的其他批次", "舊版報告，沒有主機與批次編號", "執行位置不適用")
# 無效：屬於這個批次，或無法確認不屬於。沒有處理之前不能送審
INCOMPLETE, DAMAGED, MISMATCH, CHANGED, UNREGISTERED, MISSING = "當次資料不完整", "當次報告損壞", "原始樣本與判定不一致", "內容和登記時不同", "沒有登記", "登記過的報告不見了"
INVALID = (INCOMPLETE, DAMAGED, MISMATCH, CHANGED, UNREGISTERED, MISSING)
OPEN, WAITING, REVIEW, FIXED = "目前仍存在", "已處理，等待重新驗收", "已重新驗收，等待專案擁有者評估觀察結果", "重新驗收後已修正"
HISTORY, ELSEWHERE = "歷史失敗，還沒有處理並重新驗收同一項目", "歷史失敗，這台主機已重新驗收通過，原本的主機仍要自己處理"
CLOSED = (FIXED, ELSEWHERE)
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
    order: int = -1                                  # 在那台裝置登記的先後；-1 是沒有登記
    rows: Tuple[Dict[str, str], ...] = ()
    results: Tuple[Tuple[str, str, str], ...] = ()   # 量到的項目、情境與判定；同一個項目可能有幾種量測
    safety: FrozenSet[str] = frozenset()
    current: bool = False                            # 屬於這個批次
    origin: str = ""
    host: str = ""
    machine: str = ""                                # 量測那台裝置的環境

    @property
    def keys(self) -> FrozenSet[Key]:
        return frozenset((code, name) for code, name, _status in self.results)

    @property
    def failed(self) -> FrozenSet[Key]:
        return frozenset((code, name) for code, name, status in self.results if status == rules.FAIL)

    def status(self, key: Key) -> str:
        """同一個項目的幾種量測取最差的；有安全性失敗的報告，裡面的任何結果都不能當成通過。"""
        return rules.FAIL if self.safety else rules.worst(status for code, name, status in self.results if (code, name) == key)


class Evidence(NamedTuple):
    """處理之後的重新驗收：每一個需要證明的項目目前的結果，以及依據的報告。"""
    statuses: Dict[Key, str]
    reports: List[str]


class Failure(NamedTuple):
    item: Item
    state: str
    evidence: Evidence


class Summary:
    def __init__(self, items: List[Item], batch: Batch, journal: Journal) -> None:
        self.items, self.batch, self.journal, self.handled = items, batch, journal, journal.handled
        self.accepted = [item for item in items if item.kind == ACCEPTED]
        self.failures = [self._judge(item) for item in items if item.kind != SIMULATED and (item.safety or item.current and (item.failed or item.kind == MISMATCH))]
        self.invalid = [item for item in items if item.kind in INVALID and item.id not in self.handled]
        self.journal_damaged = f"journal-{journal.damaged}" if journal.damaged and f"journal-{journal.damaged}" not in self.handled else ""  # 之後又多損壞幾行時，要重新處理
        self.rows = self._rows()
        self.missing = rules.missing(self.rows)
        self.scope = rules.scope(self.rows)

    # ── 失敗有沒有修正 ──────────────────────────────────────

    def _handling(self, item: Item) -> Optional[Handling]:
        """最後一次有效的處理；安全性失敗要有專案擁有者同意。"""
        return next((found for found in reversed(self.journal.handlings.get(item.id, [])) if found.approved or not item.safety), None)

    def _after(self, other: Item, handling: Handling) -> bool:
        """量測是不是在處理之後登記的。只看登記的先後，不看時間：不同裝置的時間不能互相比較，測試機的時間還會被調整。無法證明時是否。"""
        if other.order < 0:
            return False
        if other.device == self.batch.device:
            return other.order > handling.order
        start = self.journal.retests.get((handling.code, other.device)) if handling.code else None
        return start is not None and other.order > start

    def _comparable(self, item: Item, other: Item) -> bool:
        """同一台裝置；測試機換了一台時環境要相同。外部裝置只是客人的角色，受測的是同一台主機，路徑已經在情境名稱裡。"""
        if acceptance.ORIGINS[acceptance.FORMAL_HOST] in (item.origin, other.origin):  # 正式主機的失敗只由這台正式主機證明
            return item.origin == other.origin and other.device == self.batch.host
        if other.device == item.device:
            return True
        return bool(item.origin) and item.origin == other.origin and (item.origin == acceptance.ORIGINS[acceptance.EXTERNAL] or bool(item.machine) and item.machine == other.machine)

    @staticmethod
    def _needed(item: Item) -> FrozenSet[Key]:
        """要重新證明的項目：安全性失敗，或判定和樣本不一致時，是整份報告的每一個項目。"""
        return item.keys if item.safety or not item.failed else item.failed

    def _evidence(self, item: Item, handling: Handling) -> Evidence:
        later = [other for other in self.items if other.kind in (ACCEPTED, WRONG_PLACE) and other.current and other.id != item.id
                 and self._comparable(item, other) and self._after(other, handling)]
        needed = self._needed(item)
        if not needed:  # 報告損壞，只知道是哪一個案例
            needed = frozenset(key for other in later if other.case == item.case for key in other.keys)
        statuses, used = {}, []
        for key in sorted(needed):
            last = _last(other for other in later if key in other.keys)
            statuses[key] = rules.worst((other.status(key) for other in last), default=rules.NOT_RUN)
            used += last
            if key[1] != rules.MANUAL and key[0].startswith("E") and statuses[key] == rules.WAITING:  # 工具留下「需要人工確認」，由處理之後的人工紀錄補上
                manual = (key[0], rules.MANUAL)
                records = _last(other for other in later if manual in other.keys)
                if records and all(other.status(manual) == rules.PASS for other in records):
                    statuses[key] = rules.PASS
                    used += records
        return Evidence(statuses, sorted({other.id for other in used}))

    def _judge(self, item: Item) -> Failure:
        """順序固定：失敗、處理與核准、重新驗收、每一個項目都有正面的通過結果。「不是未通過」不算通過。"""
        handling = self._handling(item)
        if handling is None:
            return Failure(item, OPEN if item.current else HISTORY, Evidence({}, []))
        evidence = self._evidence(item, handling)
        closing = {rules.CLOSING[status] for status in evidence.statuses.values()} or {rules.NEVER}
        known = bool(self._needed(item))  # 不知道原本是哪些項目時，不能自動判斷已經全部重新驗收
        if rules.NEVER in closing:
            state = WAITING
        elif closing == {rules.PROVES} and known or any(order > handling.order and set(evidence.reports) <= set(seen) for order, seen in self.journal.reviews.get(item.id, [])):
            state = FIXED if item.current or item.host == self.batch.host else ELSEWHERE
        else:
            state = REVIEW
        return Failure(item, state, evidence)

    def _rows(self) -> Dict[str, List[Dict[str, str]]]:
        """每一個項目與情境採用每台裝置最後登記的有效結果；不同裝置無法確認先後，所以都算。還沒修正的失敗一定留著。"""
        last: Dict[Tuple[str, str, str, str], Tuple[Item, List[Dict[str, str]]]] = {}
        found: Dict[str, List[Dict[str, str]]] = {}
        for item in self.accepted:
            groups: Dict[Tuple[str, str, str, str], List[Dict[str, str]]] = {}
            for row in item.rows:  # 一份報告裡同一個項目可能有幾種量測，全部都算
                groups.setdefault((row["編號"], row["情境"], item.case if row["編號"] == "L13" else "", item.device), []).append(row)
            for key, rows in groups.items():
                if key not in last or item.order > last[key][0].order:
                    last[key] = (item, rows)
        for (code, *_rest), (item, rows) in last.items():
            found.setdefault(code, []).extend({**row, "案例": item.case} for row in rows if row["判定"] != rules.FAIL)
        for failure in self.unresolved:
            for code, name in failure.item.failed:
                if code in rules.CASES or code in rules.PERFORMANCE:
                    found.setdefault(code, []).append({"編號": code, "情境": name, "判定": rules.FAIL, "說明": failure.state, "案例": failure.item.case})
        return found

    # ── 結論 ────────────────────────────────────────────────

    @property
    def unresolved(self) -> List[Failure]:
        return [failure for failure in self.failures if failure.state not in CLOSED]

    @property
    def ready(self) -> bool:
        return not (self.invalid or self.journal_damaged or self.unresolved or self.missing)

    def unsafe_ids(self) -> Set[str]:
        """需要專案擁有者同意才能處理的。"""
        return {failure.item.id for failure in self.unresolved if failure.item.safety} | ({self.journal_damaged} - {""})

    def awaiting_review(self) -> Dict[str, List[str]]:
        """重新驗收得到觀察結果、要由專案擁有者評估的失敗，以及要看的報告。"""
        return {failure.item.id: failure.evidence.reports for failure in self.failures if failure.state == REVIEW}

    def open_ids(self) -> Set[str]:
        return {failure.item.id for failure in self.failures if failure.state in (OPEN, HISTORY) and failure.item.id} | {item.id for item in self.invalid if item.id} | ({self.journal_damaged} - {""})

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
        lines += ["", f"安全性失敗：{len(safety)} 份，其中 {sum(failure.state not in CLOSED for failure in safety)} 份還沒有修正", *map(self._failure, safety)]
        lines += [f"其他未通過：{len(plain)} 份，其中 {sum(failure.state not in CLOSED for failure in plain)} 份還沒有修正", *map(self._failure, plain)]
        simulated = sum(bool(item.safety) for item in excluded if item.kind == SIMULATED)
        lines += [f"  另有 {simulated} 份模擬資料記有安全性失敗，不列入這台主機的結果"] if simulated else []
        lines += ["", f"尚未完成的必要項目：{len(self.missing)} 項", *(f"  {code} {title}：{status}" for code, title, status in self.missing)]
        scope = self.scope
        lines += ["", "1. 這台主機的 Standard：" + ("已完成" if scope.standard_done else "還沒有完成") + f"（效能情境 {scope.standard[0]}／{scope.standard[1]}，環境檢查{'已完成' if scope.environment else '還沒有完成'}）",
                  "2. 代表主機的 Full：" + ("已由人工確認完成" if scope.representative == rules.PASS else f"還沒有確認（F1 {scope.representative}）")
                  + f"。這台主機自己的 Full：{scope.full[0]}／{scope.full[1]}。工具沒有核對別台主機的報告，也不能用來補足這台的 Standard",
                  "3. 專案整體的必要驗收（以這台主機的紀錄來看）：" + ("已完成" if not self.missing else f"還沒有完成，缺 {len(self.missing)} 項"),
                  "4. 需要追加驗收的硬體差異：" + {rules.PASS: "沒有，由人工確認", rules.FAIL: "有，這台主機需要追加驗收"}.get(scope.hardware, f"還沒有確認（F2 {scope.hardware}）"),
                  f"   這台主機：{'；'.join(f'{name} {value}' for name, value in self.batch.about['環境'].items() if name != '套件鎖檔')}"]
        owner = rules.owner_items()
        lines += ["", f"另外由專案擁有者決定或核准，不在這個結論裡：{'、'.join(owner)}"]
        why = [text for wrong, text in ((self.missing, "還有必要項目沒有完成"), (self.invalid or self.journal_damaged, "有無效的報告還沒有處理"), (self.unresolved, "有失敗還沒有修正")) if wrong]
        lines += ["", f"5. 是否具備送審條件：{'是' if self.ready else '否，' + '；'.join(why)}", "具備送審條件不代表核准正式部署；報告的樣本是不是真的，仍然要由送審的人負責。"]
        return "\n".join(lines) + "\n"

    def _failure(self, failure: Failure) -> str:
        item = failure.item
        what = "、".join(sorted({code for code, _name in item.failed})) or item.case
        return f"  [{failure.state}] {item.id or item.name} {what}" + (f"，違反 {'、'.join(sorted(item.safety))}" if item.safety else "") \
            + (f"，來源：{item.kind}" if item.kind != ACCEPTED else "") + "".join(f"\n    {line}" for line in self._steps(failure))

    def _steps(self, failure: Failure) -> List[str]:
        """每一次處理，以及處理之後的重新驗收；順序以登記紀錄的筆數為準。"""
        item, lines = failure.item, []
        place = "這台主機" if item.device == self.batch.device else f"裝置 {item.device[:8]}" if item.device else "無法確認的裝置"
        lines.append(f"失敗：{place}的登記紀錄第 {item.order + 1} 筆" if item.order >= 0 else f"失敗：{place}沒有登記這份報告")
        for handling in self.journal.handlings.get(item.id, []):
            lines.append(f"處理：這台主機的登記紀錄第 {handling.order + 1} 筆，{handling.time}，{handling.text()}，處理編號 {handling.code or '沒有（舊紀錄）'}")
        handling = self._handling(item)
        if handling is None:
            return lines
        before = [other for other in self.accepted if other.id != item.id and not other.safety and not other.failed and other.keys & (item.keys or frozenset()) and not self._after(other, handling)]
        if before:
            lines.append(f"處理之前，或無法確認在處理之後的成功：{len(before)} 份，只供歷史參考")
        if not failure.evidence.reports:
            lines.append("重新驗收：處理之後還沒有可以採用的結果" + ("" if place == "這台主機" else "；在測試機或外部裝置要先用 retest 登記處理編號"))
            return lines
        names = {other.id: other for other in self.items}
        shown = "、".join(f"{name}（{'這台主機' if names[name].device == self.batch.device else '裝置 ' + names[name].device[:8]}的登記紀錄第 {names[name].order + 1} 筆）" for name in failure.evidence.reports)
        counts = {status: sum(found == status for found in failure.evidence.statuses.values()) for status in rules.RULES["statuses"]}
        lines.append(f"重新驗收：{shown}，{'、'.join(f'{status} {count} 項' for status, count in counts.items() if count)}")
        for order, seen in self.journal.reviews.get(item.id, []):
            lines.append(f"評估：這台主機的登記紀錄第 {order + 1} 筆，專案擁有者看過 {'、'.join(seen)} 並同意")
        return lines


def _last(items: Iterable[Item]) -> List[Item]:
    """每台裝置最後登記的一份。"""
    found: Dict[str, Item] = {}
    for item in items:
        if item.device not in found or item.order > found[item.device].order:
            found[item.device] = item
    return list(found.values())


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


def _results(outcomes: Iterable[Iterable[str]]) -> Tuple[Tuple[str, str, str], ...]:
    return tuple((str(code), str(name), status if status in rules.CLOSING else rules.UNDECIDED) for code, name, status in outcomes)


def _unlisted(safety: Iterable[str], results: Tuple[Tuple[str, str, str], ...]) -> FrozenSet[str]:
    """已知限制的項目重現它自己的限制時，不是新的安全性失敗；其他的全部保留。"""
    allowed = {rule for code, _name, status in results if status == rules.LIMIT for rule in rules.CASES.get(code, {}).get("limit_rules", ())} if {status for _code, _name, status in results} == {rules.LIMIT} else set()
    return frozenset(safety) - allowed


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
    results = _results(outcomes)
    safety = _unlisted(safety, results)
    item = Item(path.name, DAMAGED, problem, report_id, str(header.get("測試案例編號") or (entry.case if entry else "")).partition("\n")[0][:20], entry.device if entry else str(header.get("執行裝置編號", "")),
                entry.order if entry else -1, (), results, safety, True, str(header.get("資料來源", "")) or (acceptance.ORIGINS[acceptance.FORMAL_HOST] if entry and entry.device == batch.host else ""),
                str(header.get("受測主機編號", "")) or (batch.host if entry and entry.device == batch.host else ""), json.dumps(header["環境"], ensure_ascii=False, sort_keys=True) if header.get("環境") else "")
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
        lost = Item("", MISSING, entry.case, entry.id, entry.case, entry.device, entry.order, (), _results(entry.rows), _unlisted(entry.safety, _results(entry.rows)), entry.run == batch.run,
                    *((acceptance.ORIGINS[acceptance.FORMAL_HOST], batch.host) if entry.device == batch.host else ("", "")))
        if lost.current:
            items.append(lost)
        elif lost.safety:  # 以前的批次：檔案不在這裡是正常的，但安全性失敗仍然要看得到
            items.append(lost._replace(kind=OTHER_BATCH, reason="只有登記紀錄"))
    return Summary(items, batch, journal)
