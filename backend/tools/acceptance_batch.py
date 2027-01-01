"""驗收批次：一台正式主機的一次驗收工作，可以分很多個晚上完成。不同主機、版本、設定或環境的結果不會混在一起。

- 主機編號與批次編號都是隨機產生，不是由硬體或帳號計算，所以不能反推是哪一台電腦。
- 批次資料夾留在產生它的裝置。外部下載裝置與測試機用 join 加入同一個批次，各有自己的裝置編號。
- 每一份報告在寫入之前先登記（內容的雜湊、判定與安全性失敗），所以報告之後遺失、損壞或被改過都看得出來。

在 backend 資料夾執行：
    python tools/acceptance_batch.py start --batch <正式主機上的空資料夾>
    python tools/acceptance_batch.py join --batch <這台裝置的空資料夾> --from <從正式主機複製來的 batch.json> --origin external-client
    python tools/acceptance_batch.py record --case L1 --executed yes --conditions yes --origin formal-host --batch … --report …   人工項目的紀錄
    python tools/acceptance_batch.py handle --batch … --report … --id <報告編號> --reason test-step --owner-approved               處理失敗或無效的報告
    python tools/acceptance_batch.py retest --batch <這台裝置的批次資料夾> --code <處理編號>                                      測試機或外部裝置：重新驗收之前
    python tools/acceptance_batch.py review --batch … --report … --id <報告編號> --owner-approved                               專案擁有者評估過重新驗收的觀察結果
    python tools/acceptance_batch.py summary --batch … --report … [--save]                                                       彙整，以及是否具備送審條件
"""

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple, Union

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance  # noqa: E402
from acceptance_files import Held  # noqa: E402

BATCH, DEVICE = "batch.json", "device.json"
NONE = "沒有"  # 不屬於任何批次：模擬資料
ENVIRONMENT = ("處理器", "邏輯核心", "實體記憶體 GB", "作業系統", "Python", "磁碟種類", "檔案系統", "磁碟大小 GB", "套件鎖檔")
REASONS = {"test-step": "測試步驟或預期檔錯誤", "environment": "環境或設備問題", "file": "報告檔案損壞或遺失"}
_ID = acceptance.Matches(r"[0-9a-f]{32}")
_DIGEST = acceptance.Matches(r"[0-9a-f]{64}")
_TIME = acceptance.Matches(r"[\d: +-]{19,25}")
ROLES = (acceptance.FORMAL_HOST, acceptance.TEST_MACHINE, acceptance.EXTERNAL)
_BATCH_SCHEMA = {
    "format": acceptance.OneOf(1), "批次編號": _ID, "受測主機編號": _ID, "裝置編號": _ID, "角色": acceptance.OneOf(*ROLES), "開始時間": _TIME,
    "程式內容雜湊": _DIGEST, "負載設定雜湊": _DIGEST, "環境": {name: lambda value: acceptance.number(value) or acceptance.Text(120)(value) for name in ENVIRONMENT},
}


class Entry(NamedTuple):
    """登記的一份報告。order 是同一台裝置登記的先後：測試機的時間可能被調整過，不能只看時間。"""
    id: str
    run: str
    device: str
    order: int
    time: str
    sha: str
    case: str
    rows: List[List[str]]
    safety: List[str]


class Handling(NamedTuple):
    """正式主機登記的一次處理。order 和這台主機的報告在同一份登記紀錄，可以直接比較先後。"""
    order: int
    time: str
    reason: str
    approved: bool
    code: str  # 處理時才產生的隨機編號；舊紀錄沒有。別的裝置先登記這個編號，才能證明之後的量測在處理之後

    def text(self) -> str:
        return self.reason + ("，專案擁有者同意" if self.approved else "")


class Journal(NamedTuple):
    reports: Dict[str, Entry]
    handlings: Dict[str, List[Handling]]           # 報告編號 → 每一次處理，依先後
    reviews: Dict[str, List[Tuple[int, List[str]]]]  # 報告編號 → 專案擁有者評估過的重新驗收報告
    retests: Dict[Tuple[str, str], int]            # （處理編號, 裝置）→ 在那台裝置登記的先後
    damaged: int                                   # 看不懂的行數

    @property
    def handled(self) -> Dict[str, str]:
        """報告編號 → 最後一次處理的原因。"""
        return {report: found[-1].text() for report, found in self.handlings.items()}


def environment(storage: Optional[Path]) -> Dict[str, Any]:
    """會影響量測結果的硬體與環境；不含電腦名稱、帳號、序號與網路位址。storage 只有正式主機需要。"""
    import acceptance_host as host
    total = host.memory().get("實體記憶體 MB")
    lock = acceptance.BACKEND / "requirements.lock.txt"
    found: Dict[str, Any] = {
        "處理器": (host.cpu_model() or "讀不到")[:100], "邏輯核心": os.cpu_count(), "實體記憶體 GB": round(total / 1024) if total else None,
        "作業系統": f"{platform.system()} {platform.version() if os.name == 'nt' else platform.release()}"[:100], "Python": platform.python_version(),
        "套件鎖檔": hashlib.sha256(lock.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:12] if lock.is_file() else "讀不到"}
    if storage:
        drive, system = host.volume(storage)
        found |= {"磁碟種類": drive or "讀不到", "檔案系統": system or "讀不到", "磁碟大小 GB": round(shutil.disk_usage(storage).total / acceptance.GB)}
    return found


def _read(folder: Held, name: str) -> Dict[str, Any]:
    try:
        found = json.loads(folder.read(name))
        if not isinstance(found, dict):
            raise ValueError
        return found
    except (OSError, ValueError) as error:
        raise acceptance.AcceptanceError(f"批次資料夾的 {name} 讀不到或損壞。請用 start 或 join 建立批次") from error


class Batch:
    """這台裝置的批次資料夾。每次使用都重新確認裝置、程式、設定與環境和開始時相同。"""

    def __init__(self, folder: Union[str, Path], formal: Iterable[Union[str, Path]] = ()) -> None:
        self.folder, self.formal = Path(folder), list(formal)
        with self._held() as held:
            self.about, device = _read(held, BATCH), _read(held, DEVICE)
            try:
                acceptance.admit(self.about, _BATCH_SCHEMA, "批次")
                complete = self.about.keys() == _BATCH_SCHEMA.keys() and device["裝置編號"] == self.about["裝置編號"]
                same = device["identity"] == list(held.identity)
                self._storage = Path(device["storage"]) if device["storage"] else None
            except (KeyError, TypeError, acceptance.ReportError) as error:
                raise acceptance.AcceptanceError("批次資料夾的內容不正確") from error
        if not complete:
            raise acceptance.AcceptanceError("批次資料夾的內容不正確")
        if not same:
            raise acceptance.AcceptanceError("這個批次資料夾是從別處複製或搬來的，不能代表這台裝置。每台裝置要用 start 或 join 建立自己的")
        self.run, self.host, self.device, self.role = (self.about[name] for name in ("批次編號", "受測主機編號", "裝置編號", "角色"))

    def _held(self) -> Any:
        return acceptance.held_folder(self.folder, "批次資料夾", lambda found: acceptance.require_separate(found, self.formal))

    def require_same(self, settings: str) -> None:
        """續測之前：程式、負載設定與環境都要和批次開始時相同，否則之前的結果不能和現在的合在一起。"""
        changed = [name for name, now in (("程式內容雜湊", acceptance.code_digest()), ("負載設定雜湊", settings)) if self.about[name] != now]
        now = environment(self._storage)
        changed += [name for name in ENVIRONMENT if self.about["環境"].get(name) != now.get(name)]
        if changed:
            raise acceptance.AcceptanceError(f"和批次開始時不同：{'、'.join(changed)}。之前的結果不能和現在的合在一起，請用 start --new 開始新的批次")

    def header(self, origin: str, settings: str) -> Dict[str, Any]:
        if origin != self.role:
            raise acceptance.AcceptanceError(f"這個批次資料夾屬於 {self.role}，不能用 --origin {origin}")
        self.require_same(settings)
        return {"驗收批次": self.run, "執行裝置編號": self.device, "受測主機編號": self.host, "環境": self.about["環境"]}

    @property
    def journal(self) -> str:
        return f"journal-{self.device[:12]}.jsonl"

    def _append(self, line: Dict[str, Any]) -> None:
        with self._held() as held:
            if _read(held, BATCH) != self.about:
                raise acceptance.AcceptanceError("批次在執行途中改變，沒有登記")
            file = held.open(self.journal, write=True) if held.exists(self.journal) else held.create(self.journal)
            with file:
                end = file.seek(0, os.SEEK_END)
                broken = end and (file.seek(end - 1), file.read(1))[1] != b"\n"  # 上一次寫到一半中斷
                file.seek(end)
                file.write((b"\n" if broken else b"") + json.dumps(line, ensure_ascii=False).encode() + b"\n")
                file.flush()
                os.fsync(file.fileno())

    def register(self, header: Dict[str, Any], body: bytes, outcomes: Iterable[Iterable[str]], safety: Iterable[str]) -> None:
        """寫入報告之前呼叫：就算報告沒有寫成功，也知道有過這個結果。"""
        self._append({"種類": "報告", "報告編號": header["報告編號"], "批次": self.run, "裝置": self.device, "時間": header["開始時間"], "sha256": hashlib.sha256(body).hexdigest(),
                      "案例": header["測試案例編號"], "判定": [list(outcome) for outcome in outcomes], "違反的安全性": sorted(safety)})

    def handle(self, report: str, reason: str, approved: bool) -> str:
        code = secrets.token_hex(8)
        self._append({"種類": "處理", "報告編號": report, "批次": self.run, "裝置": self.device, "時間": _now(), "原因": REASONS[reason], "專案擁有者同意": approved, "處理編號": code})
        return code

    def retest(self, code: str) -> None:
        """這台裝置之後登記的報告，都在那次處理之後：處理之前還沒有這個編號。"""
        self._append({"種類": "重新驗收", "處理編號": code, "批次": self.run, "裝置": self.device, "時間": _now()})

    def review(self, report: str, evidence: List[str]) -> None:
        self._append({"種類": "評估", "報告編號": report, "依據": evidence, "批次": self.run, "裝置": self.device, "時間": _now(), "專案擁有者同意": True})

    def journals(self, reports: Path) -> Journal:
        """這台裝置的登記，以及和報告一起複製來的其他裝置的登記。"""
        found = Journal({}, {}, {}, {}, 0)
        damaged = 0
        with self._held() as held:
            texts = [(self.device, held.read(self.journal))] if held.exists(self.journal) else []
        for path in sorted(reports.glob("journal-*.jsonl")):
            if path.name != self.journal:
                texts.append(("", path.read_bytes()))
        for device, text in texts:  # 自己的在最前面
            for order, line in enumerate(text.splitlines()):
                try:
                    content = json.loads(line)
                    if content["種類"] == "處理":
                        if device:  # 只有正式主機的批次資料夾可以處理失敗
                            code = content.get("處理編號", "")
                            found.handlings.setdefault(content["報告編號"], []).append(Handling(
                                order, str(content.get("時間", "")), str(content["原因"]), content["專案擁有者同意"] is True, code if isinstance(code, str) else ""))
                        continue
                    if content["種類"] == "評估":
                        if device and content["專案擁有者同意"] is True:
                            found.reviews.setdefault(content["報告編號"], []).append((order, [str(name) for name in content["依據"]]))
                        continue
                    if content["種類"] == "重新驗收":
                        found.retests.setdefault((content["處理編號"], content["裝置"]), order)
                        continue
                    entry = Entry(content["報告編號"], content["批次"], content["裝置"], order, content["時間"], content["sha256"], content["案例"],
                                  [list(map(str, row)) for row in content["判定"]], [str(rule) for rule in content["違反的安全性"]])
                    if not all(isinstance(value, str) for value in (entry.id, entry.run, entry.device, entry.time, entry.sha, entry.case)) or any(len(row) != 3 for row in entry.rows):
                        raise ValueError
                    if device or entry.device != self.device:  # 別的裝置不能代替這台主機登記
                        found.reports.setdefault(entry.id, entry)
                except (ValueError, KeyError, TypeError):
                    damaged += 1
        return found._replace(damaged=damaged)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %z")


# ── 指令 ────────────────────────────────────────────────────

def _device(held: Held, storage: Optional[Path]) -> str:
    """同一個資料夾再開始新的批次時，裝置編號不變；複製來的資料夾不能沿用。"""
    if held.exists(DEVICE):
        about = _read(held, DEVICE)
        if about.get("identity") != list(held.identity) or not _ID(about.get("裝置編號")):
            raise acceptance.AcceptanceError("這個資料夾是從別處複製來的，請另外建立一個空的資料夾")
        device = about["裝置編號"]
    else:
        if held.names():
            raise acceptance.UnsafePathError("批次資料夾不是空的。請另外建立一個空的資料夾")
        device = secrets.token_hex(16)
    held.put(DEVICE, json.dumps({"裝置編號": device, "identity": list(held.identity), "storage": str(storage) if storage else ""}, ensure_ascii=False).encode())
    return device


def _create(args: argparse.Namespace, role: str, storage: Optional[Path], shared: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    with acceptance.held_folder(args.batch, "批次資料夾", lambda found: acceptance.require_separate(found, args.formal_storage)) as held:
        if held.exists(BATCH):
            if not args.new:
                raise acceptance.AcceptanceError("這個資料夾已經有進行中的批次。續測不需要重新開始；確定要開始新的批次時加上 --new")
            old = _read(held, BATCH).get("批次編號", "")
            with held.create(f"batch-{old[:8] if _ID(old) else 'old'}-{secrets.token_hex(2)}.json") as file:
                file.write(held.read(BATCH))
        device = _device(held, storage)
        about = {"format": 1, "批次編號": shared["批次編號"] if shared else secrets.token_hex(16), "受測主機編號": shared["受測主機編號"] if shared else device, "裝置編號": device,
                 "角色": role, "開始時間": _now(), "程式內容雜湊": acceptance.code_digest(), "負載設定雜湊": acceptance.settings_digest(), "環境": environment(storage)}
        acceptance.admit(about, _BATCH_SCHEMA, "批次")
        held.put(BATCH, json.dumps(about, ensure_ascii=False, indent=1).encode())
    return about


def _start(args: argparse.Namespace) -> int:
    storage = acceptance.real_folder(args.formal_storage[0] if args.formal_storage else acceptance.product_folders()["storage"], "正式 storage")
    about = _create(args, acceptance.FORMAL_HOST, storage, None)
    print(f"已開始驗收批次 {about['批次編號'][:8]}（主機 {about['受測主機編號'][:8]}）。之後每個工具都加上 --batch {args.batch}")
    print("測試機與外部裝置：把 batch.json 複製過去，用 join 加入")
    _show(about)
    return 0


def _join(args: argparse.Namespace) -> int:
    try:
        shared = json.loads(args.source.read_bytes())
        acceptance.admit(shared, _BATCH_SCHEMA, "批次")
        if shared.keys() != _BATCH_SCHEMA.keys() or shared["角色"] != acceptance.FORMAL_HOST:
            raise ValueError
    except (OSError, ValueError, AttributeError, acceptance.ReportError) as error:
        raise acceptance.AcceptanceError("--from 必須是正式主機批次資料夾裡的 batch.json") from error
    if (shared["程式內容雜湊"], shared["負載設定雜湊"]) != (acceptance.code_digest(), acceptance.settings_digest()):
        raise acceptance.AcceptanceError("這台裝置的程式或負載設定和正式主機不同，請使用相同的版本")
    about = _create(args, args.origin, None, shared)
    print(f"已加入驗收批次 {about['批次編號'][:8]}，這台裝置是 {about['裝置編號'][:8]}。完成後把報告與 journal-{about['裝置編號'][:12]}.jsonl 一起複製到正式主機的報告資料夾")
    return 0


def _show(about: Dict[str, Any]) -> None:
    for name, value in about["環境"].items():
        print(f"  {name}：{value}")


def _record(args: argparse.Namespace) -> int:
    """沒有工具能判定的項目，由操作者依手冊執行後回答。不能代替工具能量測或比對的項目。"""
    import acceptance_rules as rules
    case = args.case.partition("-")[0]
    if not rules.recordable(case):
        raise acceptance.AcceptanceError("這個項目由其他工具驗收，或要由專案擁有者決定，不能用人工紀錄")
    if not rules.allowed_at(case, acceptance.ORIGINS[args.origin]):
        raise acceptance.AcceptanceError("這個項目不在這裡執行，見 docs/acceptance.md 的執行位置")
    report = acceptance.Report("manual_record", args, "人工紀錄")
    result = rules.judge_case(case, args.executed == "yes", args.conditions == "yes")
    reason = "操作者依手冊執行後回答，工具沒有另外量測"
    lines = [f"通過條件：{rules.CASES[case]['passes']}", *(f"{name}：{value}" for name, value in result.rows().items()), f"結果：{result.status}（{reason}）"]
    content = {"分項": result.rows(), "項目結果": [{"編號": case, "情境": rules.MANUAL, "判定": result.status, "說明": reason}]}
    print("\n".join(lines))
    for path in report.save(args.report, content, SCHEMA, lines, formal=args.formal_storage):
        print(f"報告：{path}")
    return 0 if result.status == rules.PASS else acceptance.FAILED if result.status == rules.FAIL else acceptance.CANNOT_DECIDE


def _handle(args: argparse.Namespace) -> int:
    import acceptance_summary
    batch = Batch(args.batch, args.formal_storage)
    if batch.role != acceptance.FORMAL_HOST:
        raise acceptance.AcceptanceError("處理失敗的報告要在正式主機的批次資料夾執行")
    found = acceptance_summary.summarize(args.report, batch)
    if args.id not in found.open_ids():
        raise acceptance.AcceptanceError("這個批次沒有這個編號的失敗或無效報告")
    if args.id in found.unsafe_ids() and not args.owner_approved:
        raise acceptance.AcceptanceError("這份報告有安全性失敗，或登記紀錄損壞。要由專案擁有者確認原因，同意之後加上 --owner-approved")
    code = batch.handle(args.id, args.reason, args.owner_approved)
    print("已登記處理原因。原本的紀錄仍然保留；從現在開始重新驗收同一個項目，得到完整的通過結果才算修正。處理之前的成功只供參考")
    print(f"在測試機或外部裝置重新驗收時，先在那台裝置執行 acceptance_batch.py retest --batch <那台裝置的批次資料夾> --code {code}")
    return 0


def _retest(args: argparse.Namespace) -> int:
    Batch(args.batch, args.formal_storage).retest(args.code)
    print("已登記。請在這台裝置重新驗收，完成後把報告與登記紀錄（journal）一起複製到正式主機")
    return 0


def _review(args: argparse.Namespace) -> int:
    """沒有核定門檻的觀察結果不能自動解除失敗：由專案擁有者看過處理之後的報告，再登記依據。"""
    import acceptance_summary
    batch = Batch(args.batch, args.formal_storage)
    if batch.role != acceptance.FORMAL_HOST:
        raise acceptance.AcceptanceError("評估要在正式主機的批次資料夾登記")
    evidence = acceptance_summary.summarize(args.report, batch).awaiting_review().get(args.id)
    if not evidence:
        raise acceptance.AcceptanceError("這份報告沒有等待評估的重新驗收結果。要先處理，並在處理之後重新驗收")
    if not args.owner_approved:
        raise acceptance.AcceptanceError(f"專案擁有者看過重新驗收的報告 {'、'.join(evidence)} 並同意之後，才能加上 --owner-approved")
    batch.review(args.id, evidence)
    print(f"已登記專案擁有者的評估，依據是 {'、'.join(evidence)}。之後再重新量測時，要重新評估")
    return 0


def _summary(args: argparse.Namespace) -> int:
    import acceptance_summary
    batch = Batch(args.batch, args.formal_storage)
    found = acceptance_summary.summarize(args.report, batch)
    text = found.text()
    print(text, end="")
    if args.save:
        with acceptance.held_folder(args.report, "報告資料夾", lambda folder: acceptance.require_separate(folder, args.formal_storage)) as held:
            name = f"summary-{batch.run[:8]}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.txt"
            with held.create(name) as file:
                file.write(text.encode())
        print(f"彙整：{held.path / name}")
    return 0 if found.ready else acceptance.FAILED if found.unsafe_ids() or found.invalid else acceptance.CANNOT_DECIDE


SCHEMA = {
    "分項": {name: acceptance.Text(200) for name in ("測試是否正確執行", "安全控制是否符合要求", "已知的架構限制", "剩餘風險是否已接受")},
    "項目結果": [{"編號": acceptance.Matches(r"[A-Z]\d{1,2}"), "情境": acceptance.Text(60), "判定": acceptance.Text(20), "說明": acceptance.Text(200)}],
}
_REPORT_ID = re.compile(r"[0-9a-f]{16}|journal-\d{1,6}")


def _report_id(text: str) -> str:
    if not _REPORT_ID.fullmatch(text):
        raise argparse.ArgumentTypeError("請使用彙整結果列出的報告編號")
    return text


def _handling_code(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{16}", text):
        raise argparse.ArgumentTypeError("請使用 handle 顯示的處理編號")
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description="驗收批次：開始、加入、人工紀錄、處理失敗與彙整")
    sub = parser.add_subparsers(dest="command", required=True)
    start, join, record, handle, retest, review, summary = (sub.add_parser(name, help=text) for name, text in (
        ("start", "在正式主機開始一個批次"), ("join", "測試機或外部裝置加入批次"), ("record", "記錄人工項目的結果"),
        ("handle", "登記失敗或無效報告的處理原因"),
        ("retest", "在測試機或外部裝置，重新驗收之前登記處理編號"), ("review", "登記專案擁有者對重新驗收觀察結果的評估"), ("summary", "彙整這個批次，並判斷是否具備送審條件")))
    for command in (start, join, handle, retest, review, summary):
        command.add_argument("--batch", type=Path, required=True, help="這台裝置的批次資料夾，不能在服務的資料夾裡")
    for command in (start, join):
        command.add_argument("--new", action="store_true", help="結束目前的批次並開始新的；舊的結果只供歷史參考")
    join.add_argument("--from", dest="source", type=Path, required=True, help="從正式主機複製來的 batch.json")
    join.add_argument("--origin", choices=ROLES[1:], required=True)
    acceptance.add_report_options(record, "", origins=ROLES)
    record.add_argument("--executed", choices=("yes", "no"), required=True, help="有沒有照手冊的步驟完成")
    record.add_argument("--conditions", choices=("yes", "no"), required=True, help="通過條件是否全部符合")
    retest.add_argument("--code", type=_handling_code, required=True, help="handle 顯示的處理編號，彙整也會列出")
    review.add_argument("--id", type=_report_id, required=True, help="原本失敗的報告編號")
    review.add_argument("--owner-approved", action="store_true", help="專案擁有者已經看過重新驗收的報告並同意")
    for command in (handle, review, summary):
        command.add_argument("--report", type=Path, required=True, help="報告資料夾")
    handle.add_argument("--id", type=_report_id, required=True, help="報告編號")
    handle.add_argument("--reason", choices=list(REASONS), required=True, help="；".join(f"{name} {text}" for name, text in REASONS.items()))
    handle.add_argument("--owner-approved", action="store_true", help="專案擁有者已經確認原因並同意；安全性失敗必須加上")
    summary.add_argument("--save", action="store_true", help="另外在報告資料夾存成文字檔")
    for command in (start, join, record, handle, retest, review, summary):
        acceptance.add_safety_options(command)
    args = parser.parse_args()
    if args.command == "record" and not (args.report and args.batch):
        parser.error("人工紀錄需要 --report 與 --batch")
    return {"start": _start, "join": _join, "record": _record, "handle": _handle, "retest": _retest, "review": _review, "summary": _summary}[args.command](args)


if __name__ == "__main__":
    sys.modules.setdefault("acceptance_batch", sys.modules["__main__"])
    sys.exit(acceptance.run(main))
