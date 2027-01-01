"""一種負載的執行：同時取件的客人、LINE 查詢、連續收件、單筆與整場操作一起進行。由 bench_pickup_sessions.py --profile 在獨立的程序執行。

每一種操作分開計算成功、預期的拒絕、非預期錯誤與逾時。過程中同時確認安全性：停用與過期的不能取件、客人拿到的是自己的照片、
新照片屬於到達時的場次而且有期限、沒有遺失任何照片。
"""

import argparse
import asyncio
import hashlib
import itertools
import json
import logging
import os
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set

import acceptance
import acceptance_host
import bench_pickup
import load_plan
from bench_pickup import BLOCK, SafetyFailure, code_of, photo_name
from bench_pickup_sessions import HOUR, TimedLock, picture, request

OK, REFUSED, ERROR, LATE = "成功", "預期的拒絕", "非預期錯誤", "逾時"
GUEST_PHOTOS, SAME_PHOTOS = 30, 10
FTP_CHUNK = 256 * 1024


class Refused(Exception):
    """已停用或已過期的取件被拒絕：預期的結果。"""


STOPPING = (SafetyFailure, acceptance.UnsafePathError, bench_pickup.Stopped)  # 不是一次操作的錯誤：整個量測要停止


class Counter:
    """每一種操作的時間與結果。"""

    def __init__(self, samples: Dict[str, List[float]], timeout: float) -> None:
        self.samples, self.timeout = samples, timeout
        self.counts: Dict[str, Dict[str, int]] = {}
        self.kinds: Set[str] = set()

    def add(self, kind: str, result: str, spent: float) -> None:
        self.counts.setdefault(kind, dict.fromkeys((OK, REFUSED, ERROR, LATE), 0))[result] += 1
        if result in (OK, LATE):  # 拒絕不必讀照片，混在一起會讓數字變好看
            self.samples.setdefault(kind, []).append(spent)

    def wrong(self, kind: str, error: BaseException, spent: float) -> None:
        self.kinds.add(type(error).__name__)
        self.add(kind, ERROR, spent)

    async def run(self, kind: str, job: Awaitable[Any], *, cancel: bool = True) -> None:
        """cancel=False：逾時或量測結束時仍然等它做完，之後的步驟才不會和它交錯，它的錯誤與安全性失敗也不會不見。"""
        start = time.perf_counter()
        task = asyncio.ensure_future(job)
        ending: Optional[BaseException] = None
        try:
            done, _pending = await asyncio.wait({task}, timeout=self.timeout)
        except asyncio.CancelledError as error:
            done, ending = set(), error
        whole = task.done() or not cancel  # 被要求結束之前就做完的，或等它做完的：結果要算；中途取消的不算
        spent = (time.perf_counter() - start) * 1000
        result = OK if done else LATE
        if not done and cancel:
            task.cancel()
        ending = await settle(task) or ending
        error = None if task.cancelled() else task.exception()
        if isinstance(error, STOPPING):
            raise error
        if ending:
            if error and whole and not isinstance(error, Refused):
                self.wrong(kind, error, spent)
            raise ending
        if isinstance(error, Refused):
            result = REFUSED if done else LATE
        elif error and done:
            self.wrong(kind, error, spent)
            return
        elif error:
            self.kinds.add(type(error).__name__)
        self.add(kind, result, spent)


def worst(errors: Iterable[Any]) -> Optional[Exception]:
    """最重要的錯誤：路徑不安全、安全性失敗，然後才是其他的。不含取消。"""
    found = [error for error in errors if isinstance(error, Exception)]
    return next((error for kind in (acceptance.UnsafePathError, SafetyFailure, Exception) for error in found if isinstance(error, kind)), None)


async def settle(task: "asyncio.Future[Any]") -> Optional[BaseException]:
    """等它真的結束。等待期間自己被取消時記下來，由呼叫的人在處理完結果之後再拋出。"""
    ending = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            ending = error
    return ending


def _digest(path: Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def measure(args: argparse.Namespace, samples: Dict[str, List[float]]) -> Dict[str, Any]:
    logging.disable(logging.ERROR)
    data = load_plan.read(args.profiles)
    case = load_plan.scenario(data, args.profile)
    scale = load_plan.parse_scale(args.scale, data["history"])
    run = Load(args, samples, scale, case)
    try:
        asyncio.run(run.execute(args.load_seconds or case.load["seconds"]))
    except acceptance.UnsafePathError:
        raise
    except BaseException as error:
        if not isinstance(error, (SafetyFailure, bench_pickup.Stopped, Exception)):
            raise
        unsafe = [error.rule] if isinstance(error, SafetyFailure) else []
        stopped = {"停止": "剩餘空間低於安全保留"} if isinstance(error, bench_pickup.Stopped) else {}
        wrong = [] if unsafe or stopped else [f"非預期的錯誤（{type(error).__name__}）"]
        if wrong:
            import traceback
            traceback.print_exc()
        return {**run.result(), **stopped, **({"安全性": unsafe} if unsafe else {}), **({"錯誤": wrong} if wrong else {})}
    return run.result()


class Load:
    def __init__(self, args: argparse.Namespace, samples: Dict[str, List[float]], scale: load_plan.Scale, case: load_plan.Scenario) -> None:
        self.case, self.scale, self.load = case, scale, case.load
        self.counter = Counter(samples, case.timeout)
        self.numbers = itertools.count()
        self.owners: Dict[str, str] = {}     # 任何時候都要能取件的取件碼 → 檔名
        self.published: Dict[str, str] = {}  # 已經發布的檔名 → 內容的雜湊
        self.resources: List[Dict[str, Any]] = []
        self.ended = 0          # 奇數代表 same 目前已經停用或過期；每次改變都加一
        self.watch = bench_pickup.watch
        self.outside = ThreadPoolExecutor(80, thread_name_prefix="outside")  # 相機傳輸與量測自己的等待：不占用服務共用的執行緒
        self._prepare(args)

    # ── 準備 ────────────────────────────────────────────────

    def _prepare(self, args: argparse.Namespace) -> None:
        from app import config
        bench_pickup.prepare_ground(args, config)
        from app import main
        from app import intake_gate, line_bot, master_key, photo_library, pickup_access, pickup_codes, pickup_records, pickup_sessions
        self.config, self.app, self.gate, self.library = config, main.app, intake_gate, photo_library
        self.access, self.codes, self.sessions, self.line = pickup_access, pickup_codes, pickup_sessions, line_bot
        self.every = pickup_sessions.EVERY_TIME

        names = [photo_name(1_700_000_000_000, index) for index in range(self.scale.total)]
        self.content = picture(args.photo_mb)
        mine = names[-self.scale.session:]  # 最後到達的屬於目前場次
        for index, name in enumerate(names):
            bench_pickup.put_photo(name, self._unique(index) if name in mine[:SAME_PHOTOS] else b"x")
        bench_pickup.put_codes(config, json.dumps({name: code_of(index) for index, name in enumerate(names)}))
        pickup_access.before_private_dir()
        master_key.prepare()
        pickup_codes.load_photo_codes()
        photo_library.take_in_existing()
        pickup_access.confirm_upgrade(pickup_access.status()["upgrade"]["token"], {"until": None})
        ledger = pickup_access._ledger
        ledger = ledger.with_entries([(f"{index:032x}", pickup_records.ENDED, f"{index:032x}", f"{index:064x}")
                                      for index in range(self.scale.history - len(ledger.entries))])
        pickup_records.write_ledger(ledger)
        pickup_access._ledger = ledger
        self.session = self._create("目前場次")
        for start in range(0, len(mine), config.PICKUP_MOVE_MAX):
            pickup_sessions.move({name: self._seen(name) for name in mine[start:start + config.PICKUP_MOVE_MAX]}, self.session,
                                 pickup_access._data.sessions[self.session]["version"], self.every)
        self.same = {pickup_codes.code_by_file[name]: self._served(name) for name in mine[:SAME_PHOTOS]}
        # 客人取的照片屬於另一個場次：任何時候都要成功
        self._create("客人的場次")
        self.pool: Dict[str, int] = {}
        for index in range(GUEST_PHOTOS):
            name = photo_name(1_850_000_000_000, index)
            bench_pickup.put_photo(name, self._unique(1000 + index))
            code = pickup_codes.issue_code(name).code
            self.pool[code], self.owners[code] = self._served(name), name
        if len({*self.pool.values(), *self.same.values()}) != len(self.pool) + len(self.same):
            raise SystemExit("測試照片的大小沒有各不相同，量測沒有意義")
        self.solo = [photo_name(1_860_000_000_000, index) for index in range(GUEST_PHOTOS)]
        for name in self.solo:
            bench_pickup.put_photo(name, b"x")
            self.owners[pickup_codes.issue_code(name).code] = name
        self.before = {entry.name: _digest(Path(entry.path)) for entry in os.scandir(config.INCOMING_DIR)}
        self.lock = pickup_access._lock = TimedLock()  # type: ignore[assignment]
        line_bot._code_lookup = pickup_access.locate
        self.reported = {name: list(codes) for name, codes in (("客人", self.pool), ("場次", self.same))}

    def _unique(self, extra: int) -> bytes:
        """每一張的大小都不同：客人拿到的是不是自己的照片，看大小就知道。在影像資料結尾加上填充位元組，提供下載時不會被當成拍攝資訊移除。"""
        return self.content[:-2] + b"\xff" * extra + self.content[-2:]

    def _served(self, name: str) -> int:
        """客人下載時的大小：拍攝資訊會先移除。"""
        from app import photo_metadata
        return photo_metadata.plan_clean_photo(self.config.INCOMING_DIR / name).size

    def _create(self, name: str) -> str:
        self.sessions.create(name, int(time.time()) + 5 * HOUR, HOUR, secrets.token_hex(16), self.access.intake_version(), self.every)
        return self.access._data.intake["session_id"]

    def _seen(self, name: str) -> str:
        return self.access.photo_state(name)["pickup_version"]

    # ── 客人 ────────────────────────────────────────────────

    def _client(self) -> str:  # 每次換一個來源位址，不會碰到單一來源的次數限制
        index = next(self.numbers)
        return f"10.{index >> 16 & 255}.{index >> 8 & 255}.{index & 255}"

    async def _fetch(self, code: str, size: Optional[int], ending: bool) -> None:
        """size：原圖應有的大小；縮圖是 None。ending：這張照片屬於會被停用或過期的場次。"""
        ended = self.ended
        try:
            status, length = await request(self.app, f"/api/photo/{code}" + ("" if size else "/thumb"), self._client())
        except OSError:
            if ending:
                raise Refused from None  # 傳送途中停用而中斷
            raise
        if status == 404 and ending:
            raise Refused
        if status != 200:
            raise RuntimeError(f"狀態碼 {status}")
        if ending and ended % 2 and ended == self.ended:
            raise SafetyFailure("X4")
        if size and length != size:
            raise SafetyFailure("X2")

    async def _guest(self, number: int) -> None:
        """一位客人：看縮圖、下載原圖，停一下再取下一張。極端壓力時，另外也取正在停用或過期的照片。"""
        codes, same = self.reported["客人"], self.reported["場次"]
        await asyncio.sleep(self.load["think_seconds"] * number / max(1, self.case.guests))
        for turn in itertools.count(number):
            code = codes[turn % len(codes)]
            await self.counter.run("取件縮圖", self._fetch(code, None, False))
            await self.counter.run("取件原圖", self._fetch(code, self.pool[code], False))
            if self.load["revoked_pickups"]:
                code = same[turn % len(same)]
                await self.counter.run("停用或過期中的取件", self._fetch(code, self.same[code], True))
            await asyncio.sleep(self.load["think_seconds"])

    async def _ask_line(self) -> None:
        loop = asyncio.get_running_loop()

        async def ask(code: str) -> None:
            if code not in (await loop.run_in_executor(None, self.line._pickup_reply, code, self._client(), False) or ""):
                raise RuntimeError("沒有回覆連結")
        for turn in itertools.count():
            code = self.reported["客人"][turn % GUEST_PHOTOS]
            await self.counter.run("LINE 查詢", ask(code))
            await asyncio.sleep(self.load["line_seconds"])

    # ── 收件 ────────────────────────────────────────────────

    def _transfer(self, name: str, content: bytes) -> None:
        """相機 FTP：一段一段寫進 incoming。"""
        parts = [content[start:start + FTP_CHUNK] for start in range(0, len(content), FTP_CHUNK)]
        ground = bench_pickup.ground
        assert ground
        with bench_pickup.claim_space(len(content)), ground.incoming.create(name) as file:
            for part in parts:
                if self.watch and self.watch.low:
                    raise bench_pickup.Stopped
                file.write(part)
                time.sleep(self.load["ftp_seconds"] / len(parts))

    async def _photo(self) -> None:
        number = next(self.numbers)
        name, content = f"IMG_{number:07d}.jpg", self._unique(2000 + number % 5000)
        loop = asyncio.get_running_loop()
        session, arrived = self.access._data.intake["session_id"], self.access.arrival()  # 檔案開始出現時的場次
        await loop.run_in_executor(self.outside, self._transfer, name, content)
        stored: List[str] = []

        async def publish() -> None:
            found = await self.library.receive(name, self.gate.generation(), lambda: arrived)
            if not found:
                raise RuntimeError("照片沒有發布")
            stored.append(found[0])
        await self.counter.run("照片發布", publish(), cancel=False)
        if stored:
            self.published[stored[0]] = hashlib.sha256(content).hexdigest()
            data = self.access._data
            grant = data.grants[data.current(stored[0])[1]]
            if grant["session_id"] not in (session, arrived.session_id):
                raise SafetyFailure("X5")
            if data.deadline(grant) is None:
                raise SafetyFailure("X3")

    async def _camera(self, pause: float, several: int) -> None:
        """several 大於 1 時是短時間連拍：一起到達。"""
        running: Set["asyncio.Task[None]"] = set()
        ending: Optional[BaseException] = None
        try:
            while True:
                for _ in range(several):
                    running.add(asyncio.create_task(self._photo()))
                await asyncio.sleep(pause)
                for task in [task for task in running if task.done()]:
                    running.discard(task)
                    task.result()
                while len(running) > 50:  # 主機跟不上時不再累積，等前面的完成
                    await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                    for task in [task for task in running if task.done()]:
                        running.discard(task)
                        task.result()
        except BaseException as error:
            ending = error
        # 結束時已經在傳送的照片要做完，才能核對有沒有遺失；先發生的和之後發生的錯誤一起看，安全性失敗優先
        raise worst([ending, *await asyncio.gather(*running, return_exceptions=True)]) or ending

    # ── 後台操作 ────────────────────────────────────────────

    async def _single(self) -> None:
        loop, until = asyncio.get_running_loop(), int(time.time()) + 20 * HOUR
        for turn in itertools.count():
            name = self.solo[turn % len(self.solo)]
            until += 60
            await self.counter.run("單筆延長", loop.run_in_executor(
                None, lambda name=name, until=until: self.sessions.limit(name, self._seen(name), until, self.every)), cancel=False)
            await asyncio.sleep(self.load["single_seconds"])

    def _change(self, hours: float, grace: int = HOUR) -> None:
        self.sessions.change(self.session, self.access._data.sessions[self.session]["version"], int(time.time() + hours * HOUR), grace, None, self.every)

    def _require_ended(self) -> None:
        if any(self.access.locate(code) for code in self.same):
            raise SafetyFailure("X4")
        self.ended += 1

    def _expire(self) -> None:
        self.access.check_expiry()
        self._require_ended()

    def _until_due(self) -> None:
        """期限改成馬上就到；等到真的超過。"""
        from app import pickup_clock
        bench_pickup.end_soon(lambda ends: self.sessions.change(self.session, self.access._data.sessions[self.session]["version"], ends, 0, None, self.every))
        while not self.access._data.due(pickup_clock.read().certain)[0]:
            time.sleep(0.02)

    def _reopen(self) -> None:
        self.ended += 1
        self._change(5)

    def _revoke(self) -> None:
        self.sessions.revoke(self.session, self.access._data.sessions[self.session]["version"])
        if self.access._unsaved:
            raise RuntimeError("停用沒有寫入磁碟")
        self._require_ended()

    def _undo(self, data: Any, ledger: Any) -> None:
        """整場停用不能復原：只有量測時，在記憶體裡放回停用之前的授權，下一次停用照樣寫入全部檔案。"""
        with self.lock:
            self.ended += 1
            now = self.access._data.copy()
            for grant_id, grant in data.grants.items():
                if grant["session_id"] == self.session and grant["code"]:
                    now.grants[grant_id], now.by_code[grant["code"]] = grant, grant_id
                    self.codes.code_by_file[now.photos[grant["photo_id"]]["file"]] = grant["code"]
            now.sessions[self.session] = {**data.sessions[self.session], "version": now.sessions[self.session]["version"]}
            self.access._data, self.access._ledger = now, ledger

    async def _operations(self) -> None:
        loop = asyncio.get_running_loop()

        async def work(call: Callable[..., Any], *arguments: Any) -> Any:
            """執行緒裡的工作不能取消：量測結束時等它做完，核對時才不會還有人在改資料。"""
            bench_pickup.require_space()
            job = loop.run_in_executor(self.outside, call, *arguments)
            ending = await settle(job)
            found = job.result()
            if ending:
                raise ending
            return found
        for turn in itertools.count():
            began = time.monotonic()
            kind = self.load["operations"][turn % len(self.load["operations"])]
            if kind == "場次切換":
                await self.counter.run(kind, work(self._create, f"第 {turn} 場"), cancel=False)
            elif kind == "整場延長":
                await self.counter.run(kind, work(self._change, 8), cancel=False)
            elif kind == "整場縮短":
                await self.counter.run(kind, work(self._change, 5 + turn % 7 / 60), cancel=False)
            elif kind == "整場停用":
                before = self.access._data, self.access._ledger
                await self.counter.run(kind, work(self._revoke), cancel=False)
                await asyncio.sleep(0.1)
                await work(self._undo, *before)
            else:
                await work(self._until_due)
                await self.counter.run(kind, work(self._expire), cancel=False)
                await asyncio.sleep(0.1)
                await work(self._reopen)
            await asyncio.sleep(max(0.0, self.load["operation_seconds"] - (time.monotonic() - began)))

    async def _beat(self) -> None:
        delays = self.counter.samples.setdefault("事件迴圈的延遲", [])
        while True:
            before = time.perf_counter()
            await asyncio.sleep(0.05)
            delays.append((time.perf_counter() - before - 0.05) * 1000)

    # ── 執行與核對 ──────────────────────────────────────────

    async def execute(self, seconds: float) -> None:
        for code in self.reported["客人"]:  # 縮圖第一次要產生；活動中發布時就會產生，不算在客人的時間
            await self._fetch(code, None, False)
        jobs = [self._guest(number) for number in range(self.case.guests)]
        jobs += [self._ask_line(), self._single(), self._beat(), self._camera(self.load["photo_seconds"], 1)]
        if self.load["burst_photos"]:
            jobs.append(self._camera(self.load["burst_seconds"], int(self.load["burst_photos"])))
        if self.load["operations"]:
            jobs.append(self._operations())
        self.lock.clear()
        resources = acceptance_host.Resources(Path(os.environ["PB_TEST_STORAGE_DIR"]).parent, self.case.sample_seconds)
        self.resources = resources.samples
        tasks = [asyncio.create_task(job) for job in jobs]  # type: ignore[arg-type]
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self.outside, resources.__enter__)
        try:
            ending = time.monotonic() + seconds
            while time.monotonic() < ending and not any(task.done() for task in tasks) and not (self.watch and self.watch.low):
                await asyncio.sleep(0.1)
        finally:
            for task in tasks:
                task.cancel()
            finished = await asyncio.gather(*tasks, return_exceptions=True)
            await loop.run_in_executor(None, resources.__exit__)
            self.counter.samples["等待授權的鎖"] = self.lock.waits
            self.counter.samples["拿著授權的鎖"] = self.lock.holds
        errors = [error for error in finished if isinstance(error, Exception)]
        first = worst(errors)
        if isinstance(first, (acceptance.UnsafePathError, SafetyFailure)):
            raise first
        await loop.run_in_executor(None, self._verify)  # 有其他錯誤時也要核對：遺失或放寬比錯誤更重要
        for error in errors:
            if not isinstance(error, bench_pickup.Stopped):
                raise error
        if (self.watch and self.watch.low) or any(isinstance(error, bench_pickup.Stopped) for error in finished):
            raise bench_pickup.Stopped

    def _verify(self) -> None:
        """一張都不能少，內容也沒有改變；重新讀取磁碟上的授權檔，客人的取件碼仍然對應到自己的照片，而且可以取件。"""
        from app import pickup_clock, pickup_data
        incoming, photos = self.config.INCOMING_DIR, {**self.before, **self.published}
        for name, digest in photos.items():
            try:
                same = _digest(incoming / name) == digest
            except FileNotFoundError:
                same = False
            if not same:
                raise SafetyFailure("X1")
        if self.access._unsaved:
            raise RuntimeError("授權還有沒寫入磁碟的變更，不能核對")
        raw = self.config.PICKUP_ACCESS_FILE.read_bytes()
        parsed = json.loads(raw)
        if not pickup_data.intact(raw, parsed):
            raise RuntimeError("授權檔和寫入時不同")
        stored = pickup_data.Data.decode(parsed)
        if not photos.keys() <= stored.by_file.keys():
            raise SafetyFailure("X1")
        for code, name in self.owners.items():
            grant_id = stored.by_code.get(code)
            if grant_id and stored.photos[stored.grants[grant_id]["photo_id"]]["file"] != name:
                raise SafetyFailure("X2")
            if grant_id is None or stored.refusal(grant_id, pickup_clock.read()) is not None:
                raise RuntimeError("客人的取件碼在磁碟上已經不能使用")

    def result(self) -> Dict[str, Any]:
        for kind in sorted(self.counter.kinds):
            print(f"  非預期錯誤的種類：{kind}")
        return {"次數": self.counter.counts, "資源": self.resources, "發布": len(self.published)}


def budget(scale: load_plan.Scale, case: load_plan.Scenario, photo_mb: float, seconds: Optional[float]) -> Any:
    spent = seconds or case.load["seconds"]
    files, photos, records = load_plan.space(scale, load_plan.photos_in(case.load, spent) + GUEST_PHOTOS + SAME_PHOTOS, int(photo_mb * BLOCK))
    samples = int(spent * case.guests / max(case.load["think_seconds"], 0.1) * 60 + spent / case.load["line_seconds"] * 20 + spent * 300 + 100_000)
    return acceptance.Budget(files, photos, records, samples, spent + 30 + scale.total / 50, photos + records)
