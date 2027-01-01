"""分階段執行驗收的量測，可以隨時中斷，之後接續沒有完成的部分。

- quick：工具自檢與活動前快速檢查，結果一律不列入驗收。
- standard：每一台正式活動電腦都要自己完成的正常營運與營運高峰。
- full：全部張數、長期容量與極端壓力，包含 standard。由具有代表性的最低配置主機完成，不能補足別台主機的 standard。

這個工具只依序執行既有的驗收工具，不另外判定；是否具備送審條件只看 acceptance_batch.py summary。

在 backend 資料夾執行：
    python tools/acceptance_run.py --mode standard --dry-run --hours 8                         只列出步驟、時間、空間與分成幾個晚上
    python tools/acceptance_run.py --mode quick [--temp <空資料夾>]
    python tools/acceptance_run.py --mode standard --batch … --report … --temp … --baseline-source … --hours 8
"""

import argparse
import math
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance  # noqa: E402
import acceptance_rules as rules  # noqa: E402
import load_plan  # noqa: E402

HOST_CHECK = "check-host"
CONTENTS = {
    "quick": ("工具能不能執行、主機設定與時間的快速檢查", "所有正式驗收項目。結果不產生報告，也不能代替 Standard 或 Full"),
    "standard": ("環境檢查；200、500、1,000 張的單獨執行與重新啟動；A1、A2、A3 的日常營運與營運高峰",
                 "5,000 與 20,000 張、極端壓力（B1、B2），以及需要人工操作的項目（上傳、斷電、外部取件、LINE 等）"),
    "full": ("Standard 的全部內容；5,000 與 20,000 張；30 位與 50 位的極端壓力", "需要人工操作的項目（上傳、斷電、外部取件、LINE 等），見 docs/acceptance.md"),
}
_DONE, _LEFT, _BROKEN = "已完成", "未完成", "有失敗，先處理再重新驗收；已經重新驗收的，等專案擁有者評估"


class Job(NamedTuple):
    name: str
    title: str
    command: List[str]                    # 相對於 backend 的程式與參數
    budget: Optional[acceptance.Budget]   # 環境檢查沒有預估
    step: Optional[load_plan.Step]

    @property
    def seconds(self) -> float:
        return self.budget.seconds if self.budget else 60.0


def jobs(mode: str, baseline: str = "<348003c 的 backend>") -> List[Job]:
    """依設定檔列出步驟；預估與實際執行使用同一組參數。"""
    import bench_pickup
    import bench_pickup_sessions
    import load_run
    data = load_plan.read()
    found = [Job(HOST_CHECK, "環境檢查與磁碟試驗", ["tools/check_host.py"], None, None)]
    for step in load_plan.steps(data):
        if mode != "full" and not step.standard:
            continue
        if step.codes == ("P13",):
            options = ["--photos", str(step.scale.total), "--history", str(step.scale.history), "--baseline-source", baseline]
            # 產生報告時的啟動次數是最少樣本數
            args = bench_pickup.complete(bench_pickup.options().parse_args([*options, "--report", "."]))
            found.append(Job(step.name, step.title(), ["benchmarks/bench_pickup.py", *options], bench_pickup.budget(args, step.scale), step))
            continue
        options = ["--scale", f"{step.scale.total}:{step.scale.session}:{step.scale.history}", *(["--profile", step.case.name] if step.case else [])]
        args = bench_pickup_sessions.options().parse_args(options)
        budget = load_run.budget(step.scale, step.case, args.photo_mb, None) if step.case else bench_pickup_sessions.budget(args, step.scale, True)
        found.append(Job(step.name, step.title(), ["benchmarks/bench_pickup_sessions.py", *options], budget, step))
    return found


def state(job: Job, summary: Any) -> str:
    """只看這個批次已經採用的結果。失敗不會自動重新執行：要先確認原因並處理。"""
    if summary is None:
        return _LEFT
    if job.step is None:
        return _DONE if all(summary.rows.get(code) for code in rules.CASES if code.startswith("E") and rules.CASES[code]["class"] == "required") else _LEFT
    wanted = {(code, job.step.scenario) for code in job.step.codes}
    if any((failure.item.id not in summary.handled or failure.item.id in summary.awaiting_review()) and failure.item.failed & wanted for failure in summary.unresolved if failure.item.current):
        return _BROKEN
    return _DONE if rules.finished(summary.rows, job.step.codes, job.step.scenario) else _LEFT


def nights(found: List[Job], hours: float) -> List[List[Job]]:
    """依順序分配；一個步驟不會跨兩個晚上。"""
    result: List[List[Job]] = []
    spent = math.inf
    for job in found:
        if spent + job.seconds > hours * 3600:
            result.append([])
            spent = 0.0
        result[-1].append(job)
        spent += job.seconds
    return result


def _clock(seconds: float) -> str:
    hours, minutes = divmod(math.ceil(seconds / 60), 60)
    return f"{hours} 小時 {minutes:02} 分" if hours else f"{minutes} 分"


def plan(mode: str, found: List[Job], summary: Any, temp: Optional[Path], hours: Optional[float]) -> List[str]:
    included, excluded = CONTENTS[mode]
    states = {job.name: state(job, summary) for job in found}
    left = [job for job in found if states[job.name] != _DONE]
    peak = max((job.budget.peak_bytes + job.budget.report_bytes for job in left if job.budget), default=0) / acceptance.GB
    lines = [f"{mode.capitalize()}：{len(found)} 個步驟", f"  包含：{included}", f"  未包含：{excluded}", ""]
    lines += [f"  [{states[job.name]}] {job.name}　{job.title}，約 {_clock(job.seconds)}" + (f"，暫存 {job.budget.peak_bytes / acceptance.GB:.1f} GB" if job.budget else "") for job in found]
    lines += ["", f"全部約 {_clock(sum(job.seconds for job in found))}；還沒完成的約 {_clock(sum(job.seconds for job in left))}（保守預估，不含準備與人工操作）",
              f"每個步驟結束後會刪除暫存資料，同時最多使用 {peak:.1f} GB；另外要保留磁碟容量的 5%（最少 {acceptance.MIN_RESERVE_GB:.0f} GB、最多 {acceptance.MAX_RESERVE_GB:.0f} GB）"]
    if temp:
        import shutil
        usage = shutil.disk_usage(acceptance.real_folder(temp, "測試資料夾"))
        reserve = acceptance.reserve_bytes(usage.total) / acceptance.GB
        lines.append(f"這顆磁碟至少要有 {peak + reserve:.1f} GB 可用，目前有 {usage.free / acceptance.GB:.1f} GB：{'足夠' if usage.free / acceptance.GB >= peak + reserve else '不足'}")
    if hours:
        for number, night in enumerate(nights(left, hours), 1):
            lines.append(f"第 {number} 晚（約 {_clock(sum(job.seconds for job in night))}）：{'、'.join(job.name for job in night)}")
            if sum(job.seconds for job in night) > hours * 3600:
                lines.append(f"  ⚠ 這個步驟自己就超過 {hours:g} 小時，需要更長的時間")
    return lines


def _run(command: List[str]) -> int:
    print(f"\n▶ {' '.join(command[:5])}", flush=True)
    return subprocess.run([sys.executable, *(["-I"] if sys.flags.isolated else []), "-X", "utf8", str(acceptance.BACKEND / command[0]), *command[1:]], check=False).returncode


def _quick(args: argparse.Namespace) -> int:
    included, excluded = CONTENTS["quick"]
    print(f"Quick\n  包含：{included}\n  未包含：{excluded}")
    shared = [item for folder in args.formal_storage for item in ("--formal-storage", str(folder))]
    commands = [["tools/check_host.py", *shared]]
    if args.temp:  # 很小的模擬資料，只確認工具能從頭執行到清理完成
        commands.append(["benchmarks/bench_pickup_sessions.py", "--temp", str(args.temp), "--scale", "20:10:100", "--rounds", "3", "--sessions", "3", "--heavy", "2", "--lookups", "20",
                         "--photo-mb", "0.1", *shared])
    if args.dry_run:
        print("  約 2 分鐘，暫存不到 0.1 GB")
        return 0
    codes = [_run(command) for command in commands]
    # 樣本太少是預期的：這裡只確認工具能完成
    good = codes[0] in (0, acceptance.CANNOT_DECIDE) and all(code in (0, acceptance.CANNOT_DECIDE) for code in codes[1:])
    print(f"\n環境檢查：{'沒有不符合的項目，仍要看上面需要人工確認的部分' if codes[0] in (0, acceptance.CANNOT_DECIDE) else '有不符合的項目，或沒有完成'}")
    print(f"工具自檢：{'沒有執行，需要加上 --temp' if not args.temp else '完成' if codes[1] in (0, acceptance.CANNOT_DECIDE) else '沒有完成'}")
    print("Quick 只是快速檢查，不是驗收結果，不能代替 Standard 或 Full。")
    return 0 if good else acceptance.FAILED


def main() -> int:
    parser = argparse.ArgumentParser(description="分階段執行驗收的量測")
    parser.add_argument("--mode", choices=list(CONTENTS), required=True)
    parser.add_argument("--dry-run", action="store_true", help="只列出步驟、時間與空間；加上 --batch 與 --report 時標示已經完成的")
    parser.add_argument("--hours", type=float, help="這次最多執行幾小時：預估會超過時不開始下一個步驟")
    parser.add_argument("--batch", type=Path, help="正式主機的驗收批次資料夾")
    parser.add_argument("--report", type=Path, help="報告資料夾")
    parser.add_argument("--temp", type=Path, help="空的測試資料夾；要和正式 storage 同一個磁碟區")
    parser.add_argument("--baseline-source", type=Path, help="基準版本（348003c）的 backend 資料夾，重新啟動的量測需要")
    parser.add_argument("--commit", help="程式資料夾沒有 Git 紀錄時，提供完整的 Commit SHA")
    acceptance.add_safety_options(parser)
    args = parser.parse_args()
    if args.hours is not None and not 0 < args.hours <= 1000:
        parser.error("--hours 必須大於 0")
    if args.mode == "quick":
        return _quick(args)
    if bool(args.batch) != bool(args.report):
        parser.error("--batch 與 --report 要一起使用")
    if not args.dry_run and not (args.batch and args.temp and args.baseline_source):
        parser.error("需要 --batch、--report、--temp 與 --baseline-source；只想知道時間與空間時用 --dry-run")

    def look() -> Any:
        if not args.batch:
            return None
        import acceptance_batch
        import acceptance_summary
        batch = acceptance_batch.Batch(args.batch, args.formal_storage)
        if batch.role != acceptance.FORMAL_HOST:
            raise acceptance.AcceptanceError("效能只在正式主機量測，這不是正式主機的批次資料夾")
        batch.require_same(acceptance.settings_digest())
        return acceptance_summary.summarize(args.report, batch)
    found = jobs(args.mode, str(args.baseline_source) if args.baseline_source else "<348003c 的 backend>")
    summary = look()
    print("\n".join(plan(args.mode, found, summary, args.temp, args.hours)))
    if args.dry_run:
        return 0
    return _steps(args, found, summary, look)


def _steps(args: argparse.Namespace, found: List[Job], summary: Any, look: Any) -> int:
    started = time.monotonic()
    shared = ["--report", str(args.report), "--batch", str(args.batch), "--origin", acceptance.FORMAL_HOST, *(["--commit", args.commit] if args.commit else []),
              *(item for folder in args.formal_storage for item in ("--formal-storage", str(folder)))]
    tried: Dict[str, int] = {}
    why = ""
    try:
        for job in found:
            if any(failure.item.current and failure.item.id not in summary.handled for failure in summary.unresolved if failure.item.safety):
                why = "有安全性失敗還沒有處理"
                break
            if state(job, summary) != _LEFT:
                continue
            if args.hours and time.monotonic() - started + job.seconds > args.hours * 3600:
                why = f"剩下的時間不夠執行 {job.name}"
                break
            code = tried[job.name] = _run([*job.command, *(["--probe", str(args.temp)] if job.step is None else ["--temp", str(args.temp)]), *shared])
            summary = look()  # 續測之前重新確認主機、版本與設定
            if code in (acceptance.UNSAFE, acceptance.NO_SPACE):
                why = f"{job.name} 不能繼續（結束代碼 {code}）"
                break
    except KeyboardInterrupt:
        why = "由操作者中斷"
        summary = look()
    states = [state(job, summary) for job in found]
    print(f"\n{args.mode.capitalize()} 的步驟：已完成 {states.count(_DONE)}／{len(states)}，有失敗 {states.count(_BROKEN)}。" + (f"停止原因：{why}。" if why else ""))
    if states.count(_DONE) < len(states):
        print("還沒有全部完成。已經完成的結果會保留，用相同的指令就會接續；有失敗的步驟要先用 acceptance_batch.py handle 登記原因。")
    print("這裡只是量測步驟的進度，不是驗收結論。是否具備送審條件請執行 acceptance_batch.py summary")
    if any(failure.item.current for failure in summary.unresolved):
        return acceptance.FAILED
    return 0 if states.count(_DONE) == len(states) else acceptance.CANNOT_DECIDE


if __name__ == "__main__":
    sys.exit(acceptance.run(main))
