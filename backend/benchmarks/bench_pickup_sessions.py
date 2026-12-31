"""限時場次的效能量測：整場操作、過期整理，以及整場操作期間其他請求會慢多少。只用自己的暫存資料夾，作法同 bench_pickup.py。

在 backend 資料夾執行：
    python benchmarks/bench_pickup_sessions.py --temp <正式 storage 所在磁碟上的資料夾>
"""

import argparse
import asyncio
import io
import itertools
import json
import logging
import os
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterator, List

from bench_pickup import BACKEND, BLOCK, code_of, machine, photo_name, run_isolated, summary, timed

HOUR = 3600
SINGLE_P95_MS, SESSION_P95_MS = 150, 500  # 使用者核定的正式主機門檻（20,000 張）
FEW_SAMPLES = 100  # 少於這個樣本數的高百分位數只能當成初步結果
OPTIONS = ("history", "rounds", "sessions", "heavy", "lookups", "seconds", "photo_mb")
SINGLE = ("單筆延長", "新照片發布")
WHOLE = ("整場延長", "整場縮短", "整場停用", "場次切換", "過期整理")


class TimedLock:
    """取件授權的鎖，另外記下等了多久、拿著多久；同一個執行緒重複取得只算最外層。"""

    def __init__(self) -> None:
        self._lock, self._depth = threading.RLock(), threading.local()
        self.waits: List[float] = []
        self.holds: List[float] = []

    def __enter__(self) -> None:
        depth = getattr(self._depth, "value", 0)
        asked = time.perf_counter()
        self._lock.acquire()
        self._depth.value = depth + 1
        if not depth:
            self._depth.since = time.perf_counter()
            self.waits.append((self._depth.since - asked) * 1000)

    def __exit__(self, *_error: Any) -> None:
        self._depth.value -= 1
        if not self._depth.value:
            self.holds.append((time.perf_counter() - self._depth.since) * 1000)
        self._lock.release()


async def _get(app: Any, path: str, client: str) -> int:
    """不經過網路，直接送進服務的中介層與路由；回傳狀態碼。"""
    status = 0
    waiting = asyncio.Event()

    async def receive() -> Dict[str, Any]:
        if not waiting.is_set():
            waiting.set()
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(HOUR)
        return {"type": "http.disconnect"}

    async def send(message: Dict[str, Any]) -> None:
        nonlocal status
        status = message.get("status", status)

    await app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": [(b"host", b"127.0.0.1:8000")],
        "client": (client, 50000), "server": ("127.0.0.1", 8000), "state": {},
    }, receive, send)
    return status


def _picture(megabytes: float) -> bytes:
    """指定大小左右的真正 JPEG：雜訊幾乎不能壓縮，和相機照片一樣要真的讀取與縮小。"""
    from PIL import Image

    side = max(64, int((megabytes * BLOCK / 1.3) ** 0.5))
    buffer = io.BytesIO()
    Image.effect_noise((side, side), 64).convert("RGB").save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


def measure(args: argparse.Namespace) -> Dict[str, Any]:
    sys.path.insert(0, str(BACKEND))
    logging.disable(logging.ERROR)
    from app import config

    root = Path(os.environ["PB_TEST_STORAGE_DIR"]).parent.resolve()
    for path in (config.STORAGE_DIR, config.INCOMING_DIR, config.PHOTO_CODES_FILE, config.PICKUP_ACCESS_FILE, config.MFA_SECRETS_DIR):
        if not path.resolve().is_relative_to(root):
            raise SystemExit(f"資料夾沒有隔離，停止量測：{path}")
    config.create_storage_dirs()
    from app import main
    from app import line_bot, master_key, photo_library, pickup_access, pickup_clock, pickup_codes, pickup_data, pickup_records, pickup_sessions

    count = args.photos[0]
    names = [photo_name(1_700_000_000_000, index) for index in range(count)]
    for name in names:
        (config.INCOMING_DIR / name).write_bytes(b"x")
    config.PHOTO_CODES_FILE.write_text(json.dumps({name: code_of(index) for index, name in enumerate(names)}), encoding="utf-8")

    def boot() -> None:
        pickup_access._data = pickup_data.Data()
        pickup_access._guard, pickup_access._ledger = None, pickup_records.Ledger.new(complete=False)
        pickup_codes.code_by_file, pickup_codes.code_to_file = {}, {}
        pickup_access.before_private_dir()
        master_key.prepare()
        pickup_codes.load_photo_codes()
        photo_library.take_in_existing()

    boot()
    pickup_access.confirm_upgrade(pickup_access.status()["upgrade"]["token"], {"until": None})
    ledger = pickup_access._ledger
    pickup_records.write_ledger(ledger.with_entries([
        (f"{index:032x}", pickup_records.ENDED, f"{index:032x}", f"{index:064x}") for index in range(args.history - len(ledger.entries))]))
    boot()

    every = pickup_sessions.EVERY_TIME
    results: Dict[str, List[float]] = {}

    def create(name: str) -> None:
        pickup_sessions.create(name, int(time.time()) + HOUR, HOUR, secrets.token_hex(16), pickup_access.intake_version(), every)

    def change(session: str, ends_at: int, grace: int = HOUR) -> None:
        pickup_sessions.change(session, pickup_access._data.sessions[session]["version"], ends_at, grace, True, every)
        if pickup_access._unsaved:
            raise SystemExit("沒有真的寫入磁碟，量測沒有意義")

    def seen(name: str) -> str:
        return pickup_access.photo_state(name)["pickup_version"]

    create("量測")
    session = pickup_access._data.intake["session_id"]
    chunks = [names[start:start + config.PICKUP_MOVE_MAX] for start in range(0, count, config.PICKUP_MOVE_MAX)]
    results["移動照片到場次（每次最多 500 張）"] = [
        timed(lambda: pickup_sessions.move({name: seen(name) for name in chunk}, session,
                                           pickup_access._data.sessions[session]["version"], every)) for chunk in chunks]

    ends: Iterator[int] = itertools.count(int(time.time()) + 2 * HOUR)
    results["整場延長"], results["整場縮短"] = [], []
    for _ in range(args.sessions):
        later = next(ends) + 10 * HOUR
        results["整場延長"].append(timed(lambda: change(session, later)))
        results["整場縮短"].append(timed(lambda: change(session, later - 10 * HOUR)))
    until = int(time.time()) + 20 * HOUR
    results["單筆延長"] = [timed(lambda: pickup_sessions.limit(name, seen(name), until, every)) for name in names[:args.rounds]]

    # 過期整理：整場的期限剛過，背景工作把所有照片記為過期；之後重新開放，準備下一次
    results["過期整理"], results["過期後整場重新開放"] = [], []
    for _ in range(args.heavy):
        change(session, int(time.time()) + 1, 0)
        while not pickup_access._data.due(pickup_clock.read().certain)[0]:
            time.sleep(0.05)
        expired: List[int] = []
        results["過期整理"].append(timed(lambda: expired.append(pickup_access.check_expiry())))
        if expired[0] < count - args.rounds or pickup_access.locate(code_of(count - 1)):
            raise SystemExit("過期之後仍能取件，量測沒有意義")
        results["過期後整場重新開放"].append(timed(lambda: change(session, int(time.time()) + 5 * HOUR)))
        if not pickup_access.locate(code_of(count - 1)):
            raise SystemExit("重新開放後不能取件，量測沒有意義")

    content = _picture(args.photo_mb)
    results["新照片發布"] = []
    new = [photo_name(1_800_000_000_000, index) for index in range(args.rounds)]
    for name in new:
        (config.INCOMING_DIR / name).write_bytes(content)
        results["新照片發布"].append(timed(lambda: pickup_codes.issue_code(name)))
    results["取件判斷"] = [timed(lambda: pickup_access.locate(code_of(index % count))) for index in range(args.lookups)]

    codes = [pickup_codes.code_by_file[name] for name in new[:30]]
    lock = pickup_access._lock = TimedLock()  # type: ignore[assignment]
    mixed = asyncio.run(_mixed(args, main.app, lock, content, codes, {
        "change": lambda index: change(session, int(time.time()) + (8 if index % 2 else 5) * HOUR),
        "publish": photo_library.publish, "line": line_bot._pickup_reply, "folder": config.INCOMING_DIR,
        "setup": lambda: setattr(line_bot, "_code_lookup", pickup_access.locate),
    }))

    results["場次切換"] = [timed(lambda: create(f"第 {index} 場")) for index in range(args.sessions)]

    # 整場停用不能復原：每次把磁碟還原到停用之前再重新載入
    saved, folders = root / "saved", (config.PICKUP_ACCESS_FILE, config.PHOTO_CODES_FILE, config.MFA_SECRETS_DIR)
    saved.mkdir()
    for path in folders:
        shutil.copytree(path, saved / path.name) if path.is_dir() else shutil.copy2(path, saved / path.name)
    results["整場停用"] = []
    for _ in range(args.heavy):
        version = pickup_access._data.sessions[session]["version"]
        results["整場停用"].append(timed(lambda: pickup_sessions.revoke(session, version)))
        if pickup_access._unsaved or pickup_access.locate(code_of(count - 1)):
            raise SystemExit("整場停用沒有完成，量測沒有意義")
        for path in folders:
            for source in ((saved / path.name).iterdir() if path.is_dir() else [saved / path.name]):
                if source.is_file():
                    shutil.copyfile(source, path / source.name if path.is_dir() else path)
        boot()
    return {
        "照片": count, "歷史取件碼": args.history, "授權檔 MB": round(config.PICKUP_ACCESS_FILE.stat().st_size / 1e6, 2),
        "毫秒": {name: summary(values) for name, values in results.items()}, "混合負載（毫秒）": mixed, "原始樣本": results,
    }


async def _mixed(args: argparse.Namespace, app: Any, lock: TimedLock, content: bytes, codes: List[str],
                 use: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """同樣的取件、縮圖、LINE 查詢與照片發布，分別在沒有整場操作與連續整場操作時執行，差別就是客人會多等的時間。"""
    use["setup"]()
    loop, numbers = asyncio.get_running_loop(), itertools.count()

    def client() -> str:  # 每次換一個來源位址，不會碰到次數限制
        index = next(numbers)
        return f"10.{index >> 16 & 255}.{index >> 8 & 255}.{index & 255}"

    async def fetch(path: str) -> None:
        if (status := await _get(app, path, client())) != 200:
            raise SystemExit(f"混合負載的請求失敗（{status}），量測沒有意義")

    async def line(code: str) -> None:
        reply = await loop.run_in_executor(None, use["line"], code, client(), False)
        if code not in (reply or ""):
            raise SystemExit("LINE 查詢沒有取得照片，量測沒有意義")

    async def publish(name: str) -> None:
        await use["publish"](name)

    async def phase(changing: bool) -> Dict[str, List[float]]:
        samples: Dict[str, List[float]] = {name: [] for name in ("取件原圖", "取件縮圖", "LINE 查詢", "照片發布", "事件迴圈的延遲")}
        done = asyncio.Event()

        async def repeat(kind: str, pause: float, job: Callable[[str], Awaitable[None]], choose: Callable[[int], str]) -> None:
            for index in itertools.count():
                if done.is_set():
                    return
                argument = choose(index)
                start = time.perf_counter()
                await job(argument)
                samples[kind].append((time.perf_counter() - start) * 1000)
                await asyncio.sleep(pause)

        def arrive(_index: int) -> str:
            name = photo_name(1_900_000_000_000, next(numbers))
            (use["folder"] / name).write_bytes(content)
            return name

        async def beat() -> None:
            while not done.is_set():
                before = time.perf_counter()
                await asyncio.sleep(0.005)
                samples["事件迴圈的延遲"].append((time.perf_counter() - before - 0.005) * 1000)

        def code(index: int) -> str:
            return codes[index % len(codes)]

        jobs = [asyncio.create_task(job) for job in (
            repeat("取件原圖", 0.05, fetch, lambda index: f"/api/photo/{code(index)}"),
            repeat("取件縮圖", 0.05, fetch, lambda index: f"/api/photo/{code(index)}/thumb"),
            repeat("LINE 查詢", 0.02, line, code), repeat("照片發布", 0.2, publish, arrive), beat())]
        lock.waits.clear()
        lock.holds.clear()
        operations: List[float] = []
        ending = time.perf_counter() + args.seconds
        while time.perf_counter() < ending and not any(job.done() for job in jobs):
            if changing:
                start = time.perf_counter()
                await loop.run_in_executor(None, use["change"], len(operations))
                operations.append((time.perf_counter() - start) * 1000)
            await asyncio.sleep(0.1)
        done.set()
        await asyncio.gather(*jobs)
        samples["等待授權的鎖"], samples["拿著授權的鎖"] = list(lock.waits), list(lock.holds)
        if operations:
            samples["整場延長與縮短"] = operations
        return samples

    await fetch(f"/api/photo/{codes[0]}/thumb")
    return {title: {name: summary(values) for name, values in (await phase(changing)).items() if values}
            for title, changing in (("沒有整場操作", False), ("連續整場操作", True))}


def verdict(result: Dict[str, Any]) -> Dict[str, bool]:
    ms, mixed = result["毫秒"], result["混合負載（毫秒）"]["連續整場操作"]
    return {
        f"單筆 P95 < {SINGLE_P95_MS} ms": max(ms[name]["P95"] for name in SINGLE) < SINGLE_P95_MS,
        f"整場操作 P95 < {SESSION_P95_MS} ms": max(ms[name]["P95"] for name in WHOLE) < SESSION_P95_MS,
        f"混合負載時整場操作 P95 < {SESSION_P95_MS} ms": mixed["整場延長與縮短"]["P95"] < SESSION_P95_MS,
    }


def _print(title: str, rows: Dict[str, Dict[str, float]]) -> None:
    print(f"  ── {title}")
    for name, values in rows.items():
        few = "　（樣本少，初步結果）" if values["樣本"] < FEW_SAMPLES else ""
        print(f"  {name}：" + "，".join(f"{key} {value:,}" for key, value in values.items()) + few)


def main() -> int:
    parser = argparse.ArgumentParser(description="限時場次的效能量測（只用暫存資料夾）")
    parser.add_argument("--temp", type=Path, help="暫存資料夾建立在哪裡；要和正式 storage 同一顆磁碟，結果才有意義")
    parser.add_argument("--photos", type=int, nargs="+", default=[1000, 5000, 20000], help="一個場次的照片張數")
    parser.add_argument("--history", type=int, default=100_000, help="歷史取件碼筆數")
    parser.add_argument("--rounds", type=int, default=200, help="單筆延長與發布各量幾次")
    parser.add_argument("--sessions", type=int, default=100, help="整場延長、縮短與切換各量幾次")
    parser.add_argument("--heavy", type=int, default=100, help="過期整理與整場停用各量幾次")
    parser.add_argument("--lookups", type=int, default=2000, help="取件判斷量幾次")
    parser.add_argument("--seconds", type=int, default=60, help="混合負載的兩個階段各執行幾秒")
    parser.add_argument("--photo-mb", type=float, default=8, help="每張新照片的大小")
    parser.add_argument("--json", type=Path, help="另外把完整結果（含每一個樣本）存成這個檔案；已存在時不覆寫")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if min(*args.photos, args.rounds, args.sessions, args.heavy, args.lookups, args.seconds) < 1 or args.history < 0 or args.photo_mb <= 0:
        parser.error("張數、次數與大小必須大於 0")
    if args.child:
        (Path(os.environ["PB_TEST_STORAGE_DIR"]).parent / "result.json").write_text(
            json.dumps(measure(args), ensure_ascii=False), encoding="utf-8")
        return 0
    if args.temp and not args.temp.is_dir():
        parser.error(f"找不到資料夾：{args.temp}")
    if args.json and args.json.exists():
        parser.error(f"檔案已存在，不覆寫：{args.json}")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    report: Dict[str, Any] = {"環境": machine(args), "結果": []}
    for name, value in report["環境"].items():
        print(f"{name}：{value}")
    for count in args.photos:
        result = run_isolated(args, count, __file__, OPTIONS)
        result["門檻"] = verdict(result)
        report["結果"].append(result)
        print(f"\n一個場次 {count:,} 張，{result['歷史取件碼']:,} 筆歷史取件碼，授權檔 {result['授權檔 MB']} MB（單位：毫秒）")
        _print("單獨執行", result["毫秒"])
        for title, rows in result["混合負載（毫秒）"].items():
            _print(f"混合負載：{title}", rows)
        for name, passed in result["門檻"].items():
            print(f"  {'符合' if passed else '超過'}：{name}")
    print("\n門檻的結果只代表執行量測的這台主機。暫存資料已刪除。")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
