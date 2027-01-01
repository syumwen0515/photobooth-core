"""限時場次的效能量測：整場操作、過期整理，以及整場操作期間其他請求會慢多少。只用自己的工作資料夾，作法同 bench_pickup.py。

在 backend 資料夾執行：
    python benchmarks/bench_pickup_sessions.py --temp <正式 storage 所在磁碟上的空資料夾>                                單獨執行，以及連續整場操作的對照
    python benchmarks/bench_pickup_sessions.py --temp … --scale 20000:200 --report <報告資料夾>                     單獨執行的判定（系統 20,000 張、場次 200 張）
    python benchmarks/bench_pickup_sessions.py --temp … --scale 20000:200 --profile peak-A3 --report <報告資料夾>   活動負載（load_profiles.json）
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
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 嵌入版 Python 不會自己加入這個資料夾
import bench_pickup  # noqa: E402
from bench_pickup import BACKEND, BLOCK, SafetyFailure, acceptance, code_of, collect, machine, photo_name, require_space, run_kept, summary, timed  # noqa: E402

HOUR = 3600
SINGLE_P95_MS, SESSION_P95_MS = 150, 500  # 使用者核定的正式主機門檻（20,000 張）
FEW_SAMPLES = 100  # 少於這個樣本數的高百分位數只能當成初步結果
OPTIONS = ("history", "rounds", "sessions", "heavy", "lookups", "seconds", "photo_mb", "session_photos")
SINGLE = ("單筆延長", "新照片發布")
WHOLE = ("整場延長", "整場縮短", "整場停用", "整場停用（啟動後第一次）", "場次切換", "過期整理")
ARRIVED, SAME = "照片發布", "同場次的"  # SAME：被停用或過期的場次；其他場次的取件不加這三個字


class TimedLock:
    """取件授權的鎖，另外記下等了多久、拿著多久；同一個執行緒重複取得只算最外層。kind 是這個執行緒正在做的事。"""

    def __init__(self) -> None:
        self._lock, self._local = threading.RLock(), threading.local()
        self.waits: List[float] = []
        self.holds: List[float] = []
        self.waits_of: Dict[str, List[float]] = {}

    def labelled(self, kind: str, call: Callable[..., Any]) -> Callable[..., Any]:
        def run(*arguments: Any) -> Any:
            self._local.kind = kind
            try:
                return call(*arguments)
            finally:
                self._local.kind = None
        return run

    def clear(self) -> None:
        self.waits, self.holds, self.waits_of = [], [], {}

    def __enter__(self) -> None:
        depth = getattr(self._local, "value", 0)
        asked = time.perf_counter()
        self._lock.acquire()
        self._local.value = depth + 1
        if not depth:
            self._local.since = time.perf_counter()
            self.waits.append((self._local.since - asked) * 1000)
            if kind := getattr(self._local, "kind", None):
                self.waits_of.setdefault(kind, []).append(self.waits[-1])

    def __exit__(self, *_error: Any) -> None:
        self._local.value -= 1
        if not self._local.value:
            self.holds.append((time.perf_counter() - self._local.since) * 1000)
        self._lock.release()


class Steps:
    """一次操作的時間花在哪裡。只在量測時包住正式程式的函式，不改變它做的事。"""

    def __init__(self) -> None:
        self.now: Dict[str, float] = {}
        self.samples: Dict[str, List[float]] = {}

    def watch(self, owner: Any, name: str, step: str) -> None:
        call = getattr(owner, name)

        def timed_call(*arguments: Any, **options: Any) -> Any:
            start = time.perf_counter()
            try:
                return call(*arguments, **options)
            finally:
                self.now[step] = self.now.get(step, 0) + (time.perf_counter() - start) * 1000
        setattr(owner, name, timed_call)

    def run(self, operation: Callable[[], Any]) -> float:
        self.now = {}
        total = timed(operation)
        rest = total - sum(value for step, value in self.now.items() if not step.startswith("其中"))
        for step, value in {**self.now, "計算與複製": rest, "合計": total}.items():
            self.samples.setdefault(step, []).append(value)
        return total


async def request(app: Any, path: str, client: str) -> Tuple[int, int]:
    """不經過網路，直接送進服務的中介層與路由；回傳狀態碼與內容的大小。"""
    status = length = 0
    waiting = asyncio.Event()

    async def receive() -> Dict[str, Any]:
        if not waiting.is_set():
            waiting.set()
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(HOUR)
        return {"type": "http.disconnect"}

    async def send(message: Dict[str, Any]) -> None:
        nonlocal status, length
        status = message.get("status", status)
        length += len(message.get("body", b""))

    await app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": [(b"host", b"127.0.0.1:8000")],
        "client": (client, 50000), "server": ("127.0.0.1", 8000), "state": {},
    }, receive, send)
    return status, length


def picture(megabytes: float) -> bytes:
    """指定大小左右的真正 JPEG：雜訊幾乎不能壓縮，和相機照片一樣要真的讀取與縮小。"""
    from PIL import Image

    side = max(64, int((megabytes * BLOCK / 1.3) ** 0.5))
    buffer = io.BytesIO()
    Image.effect_noise((side, side), 64).convert("RGB").save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


def measure(args: argparse.Namespace, results: Dict[str, List[float]]) -> Dict[str, Any]:
    sys.path.insert(0, str(BACKEND))
    logging.disable(logging.ERROR)
    from app import config

    root = bench_pickup.isolated_root(args, config)
    config.create_storage_dirs()
    from app import main
    from app import intake_gate, line_bot, master_key, photo_library, pickup_access, pickup_clock, pickup_codes, pickup_data, pickup_records, pickup_sessions

    total = args.photos[0]
    count = args.session_photos or total  # 目前場次的張數；其他是以前累積的，維持不限期限
    names = [photo_name(1_700_000_000_000, index) for index in range(total)]
    for name in names:
        require_space()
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

    def create(name: str) -> None:
        pickup_sessions.create(name, int(time.time()) + HOUR, HOUR, secrets.token_hex(16), pickup_access.intake_version(), every)

    def change(session: str, ends_at: int, grace: int = HOUR) -> None:
        pickup_sessions.change(session, pickup_access._data.sessions[session]["version"], ends_at, grace, None, every)
        if pickup_access._unsaved:
            raise SystemExit("沒有真的寫入磁碟，量測沒有意義")

    def seen(name: str) -> str:
        return pickup_access.photo_state(name)["pickup_version"]

    names = names[:count]
    create("量測")
    session = pickup_access._data.intake["session_id"]
    chunks = [names[start:start + config.PICKUP_MOVE_MAX] for start in range(0, count, config.PICKUP_MOVE_MAX)]
    collect(results, "移動照片到場次（每次最多 500 張）", (lambda chunk=chunk: pickup_sessions.move(
        {name: seen(name) for name in chunk}, session, pickup_access._data.sessions[session]["version"], every) for chunk in chunks))

    ends: Iterator[int] = itertools.count(int(time.time()) + 2 * HOUR)
    results["整場延長"], results["整場縮短"] = [], []
    for _ in range(args.sessions):
        later = next(ends) + 10 * HOUR
        results["整場延長"].append(timed(lambda: change(session, later)))
        results["整場縮短"].append(timed(lambda: change(session, later - 10 * HOUR)))
    until = int(time.time()) + 20 * HOUR
    solo = min(args.rounds, count // 2)  # 有單筆期限的照片不受整場操作影響，所以留一半給整場操作
    collect(results, "單筆延長", (lambda index=index: pickup_sessions.limit(names[index % solo], seen(names[index % solo]), until + index, every)
                              for index in range(args.rounds)))

    # 過期整理：整場的期限剛過，背景工作把所有照片記為過期；之後重新開放，準備下一次
    results["過期整理"], results["過期後整場重新開放"] = [], []
    for _ in range(args.heavy):
        change(session, int(time.time()) + 1, 0)
        while not pickup_access._data.due(pickup_clock.read().certain)[0]:
            time.sleep(0.05)
        expired: List[int] = []
        results["過期整理"].append(timed(lambda: expired.append(pickup_access.check_expiry())))
        if expired[0] < count - solo or pickup_access.locate(code_of(count - 1)):
            raise SafetyFailure("X4")
        results["過期後整場重新開放"].append(timed(lambda: change(session, int(time.time()) + 5 * HOUR)))
        if not pickup_access.locate(code_of(count - 1)):
            raise SystemExit("重新開放後不能取件，量測沒有意義")

    content = picture(args.photo_mb)
    note = getattr(pickup_access, "note_arrival", lambda _name, arrived: arrived)
    results["新照片發布"] = []
    new = [photo_name(1_800_000_000_000, index) for index in range(args.rounds)]
    for name in new:
        require_space(len(content))
        (config.INCOMING_DIR / name).write_bytes(content)
        arrived = pickup_access.arrival()

        def publish() -> None:  # 出現時記一次，發碼之前再記一次；比較早的版本沒有到達紀錄
            note(name, arrived)
            pickup_codes.issue_code(name, note(name, arrived))
        results["新照片發布"].append(timed(publish))
    collect(results, "取件判斷", (lambda index=index: pickup_access.locate(code_of(index % total)) for index in range(args.lookups)))

    same = [pickup_codes.code_by_file[name] for name in new[:30]]
    create("其他場次")
    other = [photo_name(1_850_000_000_000, index) for index in range(30)]
    for name in other:
        require_space(len(content))
        (config.INCOMING_DIR / name).write_bytes(content)
        pickup_codes.issue_code(name)
    codes = [pickup_codes.code_by_file[name] for name in other]
    lock = pickup_access._lock = TimedLock()  # type: ignore[assignment]
    pickup_codes.issue_code = lock.labelled(ARRIVED, pickup_codes.issue_code)

    def revoke() -> None:
        done = pickup_sessions.revoke(session, pickup_access._data.sessions[session]["version"])
        if pickup_access.locate(same[0]) or pickup_access.locate(code_of(count - 1)):
            raise SafetyFailure("X4")
        if done < count or pickup_access._unsaved:
            raise SystemExit("整場停用沒有完成，量測沒有意義")

    def undo_revoke(before: Any) -> Callable[[], None]:
        """整場停用不能復原。混合負載期間只在記憶體裡放回停用之前的授權，下一次停用照樣寫入全部檔案。"""
        def undo() -> None:
            with lock:
                data = pickup_access._data.copy()
                for grant_id, grant in before[0].grants.items():
                    if grant["session_id"] == session and grant["code"]:
                        data.grants[grant_id], data.by_code[grant["code"]] = grant, grant_id
                        pickup_codes.code_by_file[data.photos[grant["photo_id"]]["file"]] = grant["code"]
                data.sessions[session] = {**before[0].sessions[session], "version": data.sessions[session]["version"]}
                pickup_access._data, pickup_access._ledger = data, before[1]
        return undo

    def revoking() -> Tuple[Callable[[], None], Callable[[], None], Callable[[], None]]:
        return lambda: None, revoke, undo_revoke((pickup_access._data, pickup_access._ledger))

    def nearly_over() -> None:
        change(session, int(time.time()) + 1, 0)
        while not pickup_access._data.due(pickup_clock.read().certain)[0]:
            time.sleep(0.02)

    async def receive(name: str) -> None:
        """相機照片的完整流程：到達紀錄、改名、授權、統計與通知；不含等待檔案寫完。"""
        arrived = pickup_access.arrival()
        await asyncio.get_running_loop().run_in_executor(None, note, name, arrived)
        if not await photo_library.receive(name, intake_gate.generation(), lambda: arrived):
            raise SystemExit("照片沒有發布，量測沒有意義")

    def switch() -> None:
        create(f"第 {next(ends)} 場")

    mixed = {} if args.alone else asyncio.run(_mixed(args, main.app, lock, content, codes, same, {
        "整場延長與縮短": lambda: (lambda: None, lambda: change(session, int(time.time()) + 5 * HOUR + next(ends) % 2 * 3 * HOUR), lambda: None),
        "整場停用": revoking,
        "大量照片同時過期": lambda: (nearly_over, pickup_access.check_expiry, lambda: change(session, int(time.time()) + 5 * HOUR)),
        "場次切換": lambda: (lambda: None, switch, lambda: None),
        "publish": receive, "line": line_bot._pickup_reply, "folder": config.INCOMING_DIR,
        "setup": lambda: setattr(line_bot, "_code_lookup", pickup_access.locate),
    }))

    collect(results, "場次切換", (lambda index=index: create(f"第 {index} 場") for index in range(args.sessions)))

    # 整場停用不能復原：每次把磁碟還原到停用之前再重新載入。啟動後第一次要重新編碼整份歷史紀錄，之後只加上新的，所以分開量
    pickup_records.write_ledger(pickup_access._ledger)  # undo_revoke() 只放回記憶體
    saved, folders = root / "saved", (config.PICKUP_ACCESS_FILE, config.PHOTO_CODES_FILE, config.MFA_SECRETS_DIR)
    saved.mkdir()
    for path in folders:
        shutil.copytree(path, saved / path.name) if path.is_dir() else shutil.copy2(path, saved / path.name)
    spent = {False: Steps(), True: Steps()}
    current = [spent[False]]
    for owner, name, step in (
            (pickup_records, "write_ledger", "歷史紀錄處理與寫入"), (pickup_access, "_write_access", "授權檔寫入"),
            (pickup_records, "write_guard", "確認紀錄寫入"), (pickup_access, "_project_or_warn", "舊版副本更新"),
            (os, "fsync", "其中：磁碟同步"), (pickup_data.Data, "encode", "其中：授權檔編碼"), (pickup_records.Ledger, "encode", "其中：歷史紀錄編碼")):
        for warm, steps in spent.items():
            _watch_when(steps, owner, name, step, lambda warm=warm: current[0] is spent[warm])
    results["整場停用（啟動後第一次）"], results["整場停用"] = [], []
    for warm in (False, True) * args.heavy:
        if warm:
            pickup_records.write_ledger(pickup_access._ledger)
        require_space()
        current[0] = spent[warm]
        results["整場停用" if warm else "整場停用（啟動後第一次）"].append(spent[warm].run(revoke))
        for path in folders:
            for source in ((saved / path.name).iterdir() if path.is_dir() else [saved / path.name]):
                if source.is_file():
                    shutil.copyfile(source, path / source.name if path.is_dir() else path)
        boot()
    return {
        "照片": total, "場次照片": count, "歷史取件碼": args.history, "授權檔 MB": round(config.PICKUP_ACCESS_FILE.stat().st_size / 1e6, 2),
        "毫秒": {name: summary(values) for name, values in results.items()}, "混合負載（毫秒）": {title: _summaries(kinds) for title, kinds in mixed.items()},
        "整場停用的步驟（毫秒）": {name: _summaries(spent[warm].samples) for name, warm in (("啟動後第一次", False), ("之後", True))},
        "原始樣本": {**results, "混合負載": mixed, "整場停用的步驟": {"啟動後第一次": spent[False].samples, "之後": spent[True].samples}},
    }


def _watch_when(steps: Steps, owner: Any, name: str, step: str, active: Callable[[], bool]) -> None:
    plain = getattr(owner, name)
    steps.watch(owner, name, step)
    watched = getattr(owner, name)

    def choose(*arguments: Any, **options: Any) -> Any:
        return (watched if active() else plain)(*arguments, **options)
    setattr(owner, name, choose)


def _summaries(samples: Dict[str, List[float]]) -> Dict[str, Dict[str, float]]:
    return {name: summary(values) for name, values in samples.items() if values}


Operation = Tuple[Callable[[], None], Callable[[], Any], Callable[[], None]]  # 準備、要量的操作、恢復


async def _mixed(args: argparse.Namespace, app: Any, lock: TimedLock, content: bytes, codes: List[str], same: List[str],
                 use: Dict[str, Any]) -> Dict[str, Dict[str, List[float]]]:
    """同樣的取件、縮圖、LINE 查詢與照片發布，分別在沒有整場操作與連續整場操作時執行，差別就是客人會多等的時間。

    codes 屬於其他場次，任何時候都要成功；same 屬於正在停用或過期的場次，成功與拒絕分開記錄：拒絕不必讀照片，混在一起會讓數字變好看。
    """
    use["setup"]()
    loop, numbers = asyncio.get_running_loop(), itertools.count()

    def client() -> str:  # 每次換一個來源位址，不會碰到次數限制
        index = next(numbers)
        return f"10.{index >> 16 & 255}.{index >> 8 & 255}.{index & 255}"

    async def fetch(path: str) -> str:
        try:
            status, _length = await request(app, path, client())
        except OSError:
            return "：傳送途中停用而中斷"
        if status not in (200, 404):
            raise SystemExit(f"混合負載的請求失敗（{status}），量測沒有意義")
        return "" if status == 200 else "：拒絕"

    async def line(code: str) -> str:
        return "" if code in (await loop.run_in_executor(None, use["line"], code, client(), False) or "") else "：拒絕"

    async def publish(name: str) -> str:
        await use["publish"](name)
        return ""

    async def phase(title: str) -> Dict[str, List[float]]:
        samples: Dict[str, List[float]] = {}
        done = asyncio.Event()

        async def repeat(kind: str, pause: float, job: Callable[[str], Awaitable[str]], choose: Callable[[int], str], may_refuse: bool = False) -> None:
            for index in itertools.count():
                if done.is_set():
                    return
                argument = choose(index)
                start = time.perf_counter()
                refused = await job(argument)
                if refused and not may_refuse:
                    raise SystemExit(f"{title}期間，{kind}沒有成功{refused}，量測沒有意義")
                samples.setdefault(kind + refused, []).append((time.perf_counter() - start) * 1000)
                await asyncio.sleep(pause)

        def arrive(_index: int) -> str:
            name = f"IMG_{next(numbers):06d}.jpg"
            require_space(len(content))
            (use["folder"] / name).write_bytes(content)
            return name

        async def beat() -> None:
            while not done.is_set():
                before = time.perf_counter()
                await asyncio.sleep(0.005)
                samples.setdefault("事件迴圈的延遲", []).append((time.perf_counter() - before - 0.005) * 1000)

        def pickups(owner: str, choices: List[str], may_refuse: bool) -> List[Awaitable[None]]:
            def code(index: int) -> str:
                return choices[index % len(choices)]

            return [repeat(f"{owner}取件原圖", 0.05, fetch, lambda index: f"/api/photo/{code(index)}", may_refuse),
                    repeat(f"{owner}取件縮圖", 0.05, fetch, lambda index: f"/api/photo/{code(index)}/thumb", may_refuse),
                    repeat(f"{owner}LINE 查詢", 0.02, line, code, may_refuse)]

        ending_session = title in ("整場停用", "大量照片同時過期")
        jobs = [asyncio.create_task(job) for job in (  # type: ignore[arg-type]
            *pickups("", codes, False), *(pickups(SAME, same, True) if ending_session else ()),
            repeat(ARRIVED, 0.2, publish, arrive), beat())]
        lock.clear()
        operations: List[float] = []
        ending = time.perf_counter() + args.seconds
        while time.perf_counter() < ending and not any(job.done() for job in jobs):
            if title in use:
                prepare, operate, restore = use[title]()
                await loop.run_in_executor(None, prepare)
                start = time.perf_counter()
                await loop.run_in_executor(None, operate)
                operations.append((time.perf_counter() - start) * 1000)
                await asyncio.sleep(0.1)
                start = time.perf_counter()
                await loop.run_in_executor(None, restore)
                if title == "整場停用":  # 只有量測才有的工作，也會占用鎖：照片發布因此比實際慢，列出來才看得出多少
                    samples.setdefault("量測用的恢復", []).append((time.perf_counter() - start) * 1000)
            await asyncio.sleep(0.1)
        done.set()
        await asyncio.gather(*jobs)
        return {**samples, "等待授權的鎖": lock.waits, "照片發布等待授權的鎖": lock.waits_of.get(ARRIVED, []), "拿著授權的鎖": lock.holds, title: operations}

    for code in (codes[0], same[0]):
        await fetch(f"/api/photo/{code}/thumb")
    return {title: await phase(title) for title in ("沒有整場操作", "整場延長與縮短", "整場停用", "大量照片同時過期", "場次切換")}


def verdict(result: Dict[str, Any]) -> Dict[str, bool]:
    """單獨執行與混合負載分開判斷。單筆門檻是單獨執行的；混合負載的照片發布只拿來對照，超過時要說明原因。"""
    ms, mixed = result["毫秒"], result["混合負載（毫秒）"]
    return {
        f"單獨執行：單筆 P95 < {SINGLE_P95_MS} ms": max(ms[name]["P95"] for name in SINGLE) < SINGLE_P95_MS,
        f"單獨執行：整場操作 P95 < {SESSION_P95_MS} ms": max(ms[name]["P95"] for name in WHOLE) < SESSION_P95_MS,
        **{f"混合負載「{title}」：整場操作 P95 < {SESSION_P95_MS} ms": rows[title]["P95"] < SESSION_P95_MS for title, rows in mixed.items() if title in rows},
        **{f"混合負載「{title}」：照片發布 P95 對照 {SINGLE_P95_MS} ms": rows[ARRIVED]["P95"] < SINGLE_P95_MS for title, rows in mixed.items()},
    }


def _print(title: str, rows: Dict[str, Dict[str, float]]) -> None:
    print(f"  ── {title}")
    for name, values in rows.items():
        few = "　（樣本少，初步結果）" if values["樣本"] < FEW_SAMPLES else ""
        print(f"  {name}：" + "，".join(f"{key} {value:,}" for key, value in values.items()) + few)


def main() -> int:
    parser = argparse.ArgumentParser(description="限時場次的效能量測（只用暫存資料夾）")
    parser.add_argument("--temp", type=Path, help="空的測試資料夾；要和正式 storage 同一顆磁碟，結果才有意義")
    parser.add_argument("--photos", type=int, nargs="+", default=[1000, 5000, 20000], help="一個場次的照片張數")
    parser.add_argument("--history", type=int, default=100_000, help="歷史取件碼筆數")
    parser.add_argument("--rounds", type=int, default=200, help="單筆延長與發布各量幾次")
    parser.add_argument("--sessions", type=int, default=100, help="整場延長、縮短與切換各量幾次")
    parser.add_argument("--heavy", type=int, default=100, help="過期整理與整場停用各量幾次")
    parser.add_argument("--lookups", type=int, default=2000, help="取件判斷量幾次")
    parser.add_argument("--seconds", type=int, default=60, help="混合負載的五個階段各執行幾秒")
    parser.add_argument("--photo-mb", type=float, default=8, help="每張新照片的大小")
    parser.add_argument("--json", type=Path, help="另外把完整結果（含每一個樣本）存成這個檔案；已存在時不覆寫")
    parser.add_argument("--scale", help="系統總數:目前場次[:歷史筆數]，例如 20000:200；取代 --photos 與 --history，而且不做連續整場操作的對照")
    parser.add_argument("--profile", help="活動負載的情境，例如 daily-A1、peak-A3、stress-B2；要和 --scale 一起使用")
    parser.add_argument("--profiles", type=Path, help="自己的負載設定檔；省略時使用 load_profiles.json")
    parser.add_argument("--load-seconds", type=float, help="負載執行幾秒；省略時依設定檔，時間夠長樣本才足夠")
    parser.add_argument("--session-photos", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--alone", action="store_true", help=argparse.SUPPRESS)
    bench_pickup.add_common_options(parser)
    acceptance.add_report_options(parser, "P")
    args = parser.parse_args()
    if min(args.photos) < 2:
        parser.error("目前場次至少要有 2 張照片，才能分開量測單筆與整場操作")
    if min(*args.photos, args.rounds, args.sessions, args.heavy, args.lookups, args.seconds) < 1 or args.history < 0 or args.photo_mb <= 0:
        parser.error("張數、次數與大小必須大於 0")
    if args.child:
        if args.profile:
            import load_run
            return bench_pickup.child(args, load_run.measure)
        return bench_pickup.child(args, measure)
    if not args.temp or not args.temp.is_dir():
        parser.error(f"必須用 --temp 指定已經存在的空資料夾：{args.temp or '沒有指定'}")
    bench_pickup.check_json(parser, args)
    if args.scale or args.profile:
        return _accept(parser, args)
    if args.report:
        parser.error("報告需要用 --scale 說明系統總數與目前場次的張數")
    import load_plan
    bench_pickup.check_space(args, [_budget(args, load_plan.Scale(count, count, args.history), False) for count in args.photos])
    if args.dry_run:
        return 0
    report: Dict[str, Any] = {"環境": machine(args), "結果": []}
    for name, value in report["環境"].items():
        print(f"{name}：{value}")
    failed = stopped = False
    for count in args.photos:
        result = run_kept(args, count, __file__, OPTIONS)
        report["結果"].append(result)
        if "毫秒" not in result:
            stopped |= "停止" in result
            failed |= "停止" not in result
            print(f"\n{count:,} 張：沒有完成，以下是停止之前的樣本（單位：毫秒）")
            _print("單獨執行", _summaries(result["原始樣本"]))
            if stopped:
                print("⚠ 剩餘空間低於安全保留，不再量測其他張數", file=sys.stderr)
                break
            continue
        result["門檻"] = verdict(result)
        print(f"\n一個場次 {count:,} 張，{result['歷史取件碼']:,} 筆歷史取件碼，授權檔 {result['授權檔 MB']} MB（單位：毫秒）")
        _print("單獨執行", result["毫秒"])
        for title, rows in result["混合負載（毫秒）"].items():
            _print(f"混合負載：{title}", rows)
        for title, rows in result["整場停用的步驟（毫秒）"].items():
            _print(f"整場停用的時間花在哪裡：{title}", rows)
        for name, passed in result["門檻"].items():
            print(f"  {'符合' if passed else '超過'}：{name}")
    print("\n門檻的結果只代表執行量測的這台主機。" + ("" if failed else "暫存資料已刪除。"))
    if args.json:
        acceptance.save_raw(args.json, report, args.formal_storage)
    return acceptance.FAILED if failed else acceptance.NO_SPACE if stopped else 0


def _budget(args: argparse.Namespace, scale: Any, alone: bool) -> acceptance.Budget:
    import load_plan
    new = args.rounds + 30 + (0 if alone else args.seconds * 5 * 5)  # 連續整場操作的對照：五個階段，每 0.2 秒最多一張
    files, photos, records = load_plan.space(scale, new, int(args.photo_mb * BLOCK))
    whole = 0.1 + scale.session / 50_000 + (scale.total + scale.history) / 400_000
    seconds = 20 + scale.total / 100 + (args.sessions * 3 + args.heavy * 8) * whole + args.heavy * 1.2 + args.rounds * 0.3 + (0 if alone else args.seconds * 5)
    return acceptance.Budget(files, photos, records, 200_000, seconds, photos + records)


def _accept(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """驗收用：一種張數，單獨執行或一種負載，依 acceptance_rules.json 判定。"""
    import bench_report
    import load_plan
    import load_run
    try:
        data = load_plan.read(args.profiles)
        scale = load_plan.parse_scale(args.scale or "", data["history"])
        case = load_plan.scenario(data, args.profile) if args.profile else None
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if scale.session < 2:
        parser.error("目前場次至少要有 2 張照片，才能分開量測單筆與整場操作")
    budget = load_run.budget(scale, case, args.photo_mb, args.load_seconds) if case else _budget(args, scale, True)
    bench_pickup.check_space(args, [budget])
    if args.dry_run:
        return 0
    load = {"每張新照片 MB": args.photo_mb}
    if case:
        load |= {"情境": case.name, "類型": case.title(), "同時取件人數": case.guests, "執行秒數": args.load_seconds or case.load["seconds"], "逾時秒數": case.timeout,
                 **{_LOAD_NAMES[name]: case.load[name] for name in _LOAD_NAMES}, "連續整場操作": "、".join(case.load["operations"]) or "沒有",
                 "說明": "負載參數是測試假設，不是已確認的活動流量"}
    else:
        load |= {"單筆次數": args.rounds, "整場次數": args.sessions, "停用與過期次數": args.heavy, "取件判斷次數": args.lookups}
    report = acceptance.Report("bench_pickup_sessions", args, scale.title(), load) if args.report else None
    print(f"\n{scale.title()}；{case.title() if case else load_plan.ALONE}")
    args.history, args.session_photos = scale.history, scale.session
    extra = [f"--scale={scale.total}:{scale.session}:{scale.history}", f"--profile={case.name}"] if case else ["--alone"]
    extra += [f"--load-seconds={args.load_seconds}"] if args.load_seconds else []
    extra += [f"--profiles={args.profiles.resolve()}"] if args.profiles else []
    result = run_kept(args, scale.total, __file__, OPTIONS, extra)
    measured = bench_report.loaded(scale, case, result) if case else bench_report.alone(scale, result)
    _print(measured.name, _summaries(measured.samples))
    for name, counts in measured.counts.items():
        print(f"  {name}：" + "，".join(f"{key} {value:,}" for key, value in counts.items()))
    if args.json:
        acceptance.save_raw(args.json, {"環境": machine(args), "結果": [result]}, args.formal_storage)
    codes = [code for code in bench_report.rules.PERFORMANCE if code != "P13"]
    if report:
        return bench_report.save(report, args, [measured], codes)
    rows = bench_report.judge(measured, codes)
    print("\n".join(f"  {row['編號']} {row['判定']}：{row['說明']}" for row in rows))
    return bench_report.exit_code([measured], rows)


_LOAD_NAMES = {"think_seconds": "客人間隔秒", "photo_seconds": "照片間隔秒", "burst_photos": "連拍張數", "burst_seconds": "連拍間隔秒", "line_seconds": "LINE 間隔秒",
               "single_seconds": "單筆操作間隔秒", "ftp_seconds": "每張傳送秒", "operation_seconds": "整場操作間隔秒"}


if __name__ == "__main__":
    sys.modules.setdefault("bench_pickup_sessions", sys.modules["__main__"])  # load_run 使用同一份
    sys.exit(acceptance.run(main))
