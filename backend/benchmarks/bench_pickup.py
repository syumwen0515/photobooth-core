"""取件授權的效能量測。只使用自己在 --temp 建立的工作資料夾，結束後刪除；不讀取正式的照片、設定、取件碼或憑證，不必停止服務。

用法與結果的看法見同資料夾的 README.md。在 backend 資料夾執行：
    python benchmarks/bench_pickup.py --temp <正式 storage 所在磁碟上的空資料夾>
    python benchmarks/bench_pickup.py --temp … --baseline-source <348003c 的 backend 資料夾> --report <報告資料夾>   重新啟動的額外耗時（P13）
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence

sys.dont_write_bytecode = True
BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "tools"))
import acceptance  # noqa: E402  也會把 benchmarks 加入 sys.path：嵌入版 Python 不會自己加
import acceptance_rules as rules  # noqa: E402
from acceptance_files import Held  # noqa: E402

SETTINGS = {"PB_TEST_STORAGE_DIR": "storage", "MFA_SECRETS_DIR": "private", "LOG_DIR": "logs", "BACKUP_WORK_DIR": "backup_work"}
WRITE_P95_MS, STARTUP_MS = 150, 2000  # 使用者核定的正式主機門檻（20,000 張）
CODE_LETTERS = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
BLOCK = 1024 * 1024
OPTIONS = ("history", "rounds", "lookups", "starts", "photo_mb")


watch: Optional[acceptance.DiskWatch] = None  # 量測程序執行期間注意剩餘空間
ground: Optional[acceptance.Ground] = None  # 量測程序的工作資料夾；每一次操作之前確認沒有被調換


class Stopped(Exception):
    """剩餘空間低於安全保留：停止新增負載，保留已經量到的樣本。"""


class SafetyFailure(Exception):
    """量測期間違反安全性判定（X1 到 X5）；不論效能多好都是未通過。"""

    def __init__(self, rule: str) -> None:
        super().__init__(rule)
        self.rule = rule


def summary(values: List[float]) -> Dict[str, float]:
    """最近秩百分位數；樣本少時高百分位數就是最大值。"""
    return {"樣本": len(values), **{f"P{percent}": round(rules.percentile(values, percent), 3) for percent in (50, 95, 99)}, "最大": round(max(values), 3)}


def require_space(size: int = 0) -> None:
    """準備資料、寫入照片與每一次操作之前都要確認：資料夾還是原本的，而且再寫 size 位元組之後空間仍然足夠。"""
    if ground:
        ground.check()
    if watch and not watch.room(size):
        raise Stopped


def end_soon(change: Callable[[int], Any]) -> None:
    """把期限改成馬上就到。等授權鎖的時候可能已經超過那一秒，服務會拒絕而且不做任何變更，所以再給久一點重試。"""
    from app.pickup_sessions import WouldExpireError
    for seconds in (1, 2, 4, 8, 16):
        try:
            change(int(time.time()) + seconds)
            return
        except WouldExpireError:
            if seconds == 16:
                raise


@contextlib.contextmanager
def claim_space(size: int) -> Iterator[None]:
    """一段一段寫入時，先預留整個檔案；同時傳送的每一張都算在內。"""
    if ground:
        ground.check()
    if watch and not watch.claim(size):
        raise Stopped
    try:
        yield
    finally:
        if watch:
            watch.release(size)


def isolated_root(args: argparse.Namespace, config: Any = None) -> Path:
    """量測程序的工作資料夾。--child 也可能被直接執行，所以不相信呼叫的人：環境變數與實際使用的每一個資料夾都要在工作資料夾裡。

    沒有 config 時在載入服務的程式之前檢查，而且工作資料夾必須是剛建立、還沒有使用過的。
    """
    found = {name: os.environ.get(name, "") for name in SETTINGS}
    if not all(found.values()):
        raise acceptance.UnsafePathError("量測程序沒有自己的資料夾，沒有開始量測")
    root = acceptance.require_own_work(Path(found["PB_TEST_STORAGE_DIR"]).parent, "bench", fresh=config is None)
    acceptance.require_separate(root, args.formal_storage, product=False)
    folders = [Path(found[name]) == root / part for name, part in SETTINGS.items()]
    if config is not None:
        acceptance.require_inside(root, {
            "storage": config.STORAGE_DIR, "storage/incoming": config.INCOMING_DIR, f"storage/{config.PHOTO_CODES_FILE.name}": config.PHOTO_CODES_FILE,
            f"storage/{config.PICKUP_ACCESS_FILE.name}": config.PICKUP_ACCESS_FILE, "private": config.MFA_SECRETS_DIR, "logs": config.LOG_DIR,
            "backup_work": config.BACKUP_WORK_DIR})
    if not all(folders):
        raise acceptance.UnsafePathError("資料夾沒有隔離，沒有開始量測")
    return root


def prepare_ground(args: argparse.Namespace, config: Any) -> Path:
    """確認隔離、建立服務的資料夾並拿住它們；之後的寫入都經過 put_photo() 與 put_codes()，或先由 require_space() 確認。"""
    global ground
    root = isolated_root(args, config)
    config.create_storage_dirs()
    ground = acceptance.Ground(root, config.STORAGE_DIR, config.INCOMING_DIR, [config.MFA_SECRETS_DIR, config.LOG_DIR, config.BACKUP_WORK_DIR])
    isolated_root(args, config)  # 拿住之後再確認一次
    ground.check()
    return root


def put_photo(name: str, content: bytes) -> None:
    """放一張新照片；已經有相同名稱時拋出 FileExistsError。"""
    require_space(len(content))
    assert ground
    with ground.incoming.create(name) as file:
        file.write(content)


def put_codes(config: Any, text: str) -> None:
    content = text.encode()
    require_space(len(content))
    assert ground
    ground.storage.put(config.PHOTO_CODES_FILE.name, content)


def timed(call: Callable[[], Any]) -> float:
    require_space()
    start = time.perf_counter()
    call()
    return (time.perf_counter() - start) * 1000


def collect(results: Dict[str, List[float]], name: str, calls: Iterable[Callable[[], Any]]) -> List[float]:
    """依序執行並記下每一次的時間；中途停止時，已經量到的仍然留在 results。"""
    values = results.setdefault(name, [])
    for call in calls:
        values.append(timed(call))
    return values


def code_of(index: int) -> str:
    """不重複、分散的六碼取件碼。"""
    index, code = index * 7919 + 1, ""
    for _ in range(6):
        index, rest = divmod(index, len(CODE_LETTERS))
        code += CODE_LETTERS[rest]
    return code


def photo_name(start: int, index: int) -> str:
    return f"{start + index:013d}_p{index}.jpg"


def measure(args: argparse.Namespace, results: Dict[str, List[float]]) -> Dict[str, Any]:
    """在子程序執行；環境變數已經指向暫存資料夾。"""
    sys.path.insert(0, str(BACKEND))
    logging.disable(logging.WARNING)  # 每次模擬升級都會提醒一次
    from app import config

    prepare_ground(args, config)
    from app import app_state  # noqa: F401  其他模組要先照這個順序載入
    from app import master_key, photo_library, pickup_access, pickup_codes, pickup_data, pickup_records

    count, content = args.photos[0], os.urandom(int(args.photo_mb * BLOCK))
    names = [photo_name(1_700_000_000_000, index) for index in range(count)]
    for name in names:
        put_photo(name, b"x")
    old_codes = json.dumps({name: code_of(index) for index, name in enumerate(names)})

    def boot() -> None:
        """服務啟動時和取件有關的步驟，順序和 lifecycle 相同；記憶體先清空。"""
        pickup_access._data = pickup_data.Data()
        pickup_access._guard, pickup_access._ledger = None, pickup_records.Ledger.new(complete=False)
        pickup_codes.code_by_file, pickup_codes.code_to_file = {}, {}
        pickup_access.before_private_dir()
        master_key.prepare()
        pickup_codes.load_photo_codes()
        photo_library.take_in_existing()

    def first_boot() -> float:
        for path in (config.PICKUP_ACCESS_FILE, *(config.MFA_SECRETS_DIR / name for name in (
                config.PICKUP_GUARD_FILE_NAME, config.PICKUP_LEDGER_FILE_NAME))):
            require_space()
            path.unlink(missing_ok=True)
        put_codes(config, old_codes)
        return timed(boot)

    for _ in range(args.starts):
        results.setdefault("首次遷移的啟動", []).append(first_boot())
    pickup_access.confirm_upgrade(pickup_access.status()["upgrade"]["token"], {"until": None})  # 遷移後既有照片先暫停，等 admin 確認
    if len(pickup_codes.code_by_file) != count or not all(pickup_access.locate(code_of(index)) for index in (0, count - 1)):
        raise SystemExit("首次遷移的結果不正確，量測沒有意義")
    ledger = pickup_access._ledger  # 歷史取件碼填到指定筆數，模擬長期使用
    ledger = ledger.with_entries([(f"{index:032x}", pickup_records.ENDED, f"{index:032x}", f"{index:064x}")
                                  for index in range(args.history - len(ledger.entries))])
    pickup_records.write_ledger(ledger)
    if args.baseline_source:
        with Baseline(args.baseline_source) as baseline:  # 兩個版本輪流啟動，主機當時的負載才會相同
            for _ in range(args.starts):
                codes_before = config.PHOTO_CODES_FILE.read_bytes()
                old = baseline.boot()
                results.setdefault("基準版本的啟動", []).append(old)
                if config.PHOTO_CODES_FILE.read_bytes() != codes_before:
                    raise SystemExit("基準版本改寫了取件碼檔，量測沒有意義")
                results.setdefault("正常啟動", []).append(timed(boot))
                results.setdefault("啟動額外耗時", []).append(results["正常啟動"][-1] - old)
    else:
        collect(results, "正常啟動", [boot] * args.starts)

    new = [photo_name(1_800_000_000_000, index) for index in range(args.rounds)]
    publish = results.setdefault("新照片發布", [])
    for name in new:
        put_photo(name, content)
        publish.append(timed(lambda: pickup_codes.issue_code(name)))

    codes = [pickup_codes.code_by_file[name] for name in new]
    collect(results, "取件判斷", (lambda index=index: pickup_access.locate(code_of(index % count)) for index in range(args.lookups)))
    recheck = results.setdefault("檔案變動後的取件核對", [])
    for name, code in zip(new, codes):  # 內容相同、檔案資訊不同（例如備份軟體動過）：客人來取件時核對那一張
        path = config.INCOMING_DIR / name
        moved = path.stat().st_mtime_ns + BLOCK * 1000
        os.utime(path, ns=(moved, moved))
        recheck.append(timed(lambda: pickup_access.check_now(code)))
        if pickup_access.locate(code) != path:
            raise SystemExit("核對內容後仍不能取件，量測沒有意義")
    collect(results, "刪除照片", (lambda name=name: photo_library.delete_photos([config.INCOMING_DIR / name]) for name in new))
    single = min(args.rounds, count // 2)

    def version(name: str) -> str:
        return pickup_access.photo_state(name)["pickup_version"]

    def revoke(targets: Dict[str, str]) -> None:
        result = pickup_access.revoke(targets)
        if result.problem or result.revoked != len(targets):  # 沒有真的寫入磁碟的時間不能算進去
            raise SystemExit(f"停用沒有完成，量測沒有意義：{result.problem or result}")

    collect(results, "單筆補發", (lambda name=name: pickup_codes.reissue(name, version(name), False) for name in names[:single]))
    collect(results, "單筆停用", (lambda name=name: revoke({name: version(name)}) for name in names[:single]))
    size, batches = min(config.PICKUP_REVOKE_MAX, max(1, (count - single) // args.starts)), results.setdefault("批次停用", [])
    for start in range(single, count, size)[:args.starts]:
        targets = {name: version(name) for name in names[start:start + size]}
        batches.append(timed(lambda: revoke(targets)))
        if any(pickup_access.locate(code_of(index)) for index in range(start, start + len(targets))):
            raise SafetyFailure("X4")
    results["寫入期間事件迴圈的延遲"] = asyncio.run(loop_delay(config, pickup_codes, content))
    return {
        "照片": count, "歷史取件碼": len(ledger.entries), "每批停用": size, "授權檔 MB": round(config.PICKUP_ACCESS_FILE.stat().st_size / 1e6, 2),
        "歷史紀錄 MB": round(ledger.size / 1e6, 2), "毫秒": {name: summary(values) for name, values in results.items()},
    }


async def loop_delay(config: Any, pickup_codes: Any, content: bytes) -> List[float]:
    """背景執行緒發布照片時，事件迴圈比預定晚多久才輪到：其他客人的請求會慢這麼多。"""
    delays: List[float] = []
    loop, stopped = asyncio.get_running_loop(), False

    async def beat() -> None:
        while not stopped:
            before = time.perf_counter()
            await asyncio.sleep(0.005)
            delays.append((time.perf_counter() - before - 0.005) * 1000)

    beating = asyncio.create_task(beat())
    for index in range(20):
        name = photo_name(1_900_000_000_000, index)
        put_photo(name, content)
        await loop.run_in_executor(None, pickup_codes.issue_code, name)
    stopped = True
    await beating
    return delays


class Baseline:
    """另一個程序裡的基準版本（acceptance_rules.json 的 baseline），使用同一份資料，只執行啟動時和取件有關的步驟。"""

    def __init__(self, source: Path) -> None:
        self._process = subprocess.Popen([sys.executable, "-X", "utf8", str(Path(__file__).with_name("baseline_start.py")), str(check_baseline(source))],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def boot(self) -> float:
        assert self._process.stdin and self._process.stdout
        self._process.stdin.write("\n")
        self._process.stdin.flush()
        answer = self._process.stdout.readline()
        if not answer:
            raise SystemExit("基準版本沒有正常啟動，量測沒有意義")
        return float(answer)

    def __enter__(self) -> "Baseline":
        return self

    def __exit__(self, *_details: Any) -> None:
        self._process.communicate()


def check_baseline(source: Path) -> Path:
    """確認是指定的基準版本：比對相關檔案的內容。"""
    folder = acceptance.real_folder(source, "基準版本的資料夾")
    wanted = rules.RULES["baseline"]
    for name, digest in wanted["files"].items():
        try:
            found = hashlib.sha256((folder / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        except OSError:
            found = ""
        if found != digest:
            raise acceptance.AcceptanceError(f"這不是基準版本 {wanted['commit']} 的 backend 資料夾（{Path(name).name} 不同）")
    return folder


def child(args: argparse.Namespace, run: Callable[[argparse.Namespace, Dict[str, List[float]]], Dict[str, Any]]) -> int:
    """量測程序：不論正常完成、空間不足、違反安全性或發生錯誤，都把已經量到的樣本寫進 result.json。"""
    global watch, ground
    if getattr(args, "parent", 0):
        import acceptance_host
        acceptance_host.end_with(args.parent)
    root, results = isolated_root(args), {}  # type: Path, Dict[str, List[float]]
    watch = acceptance.DiskWatch(root, args.reserve_bytes)
    watch.standing = args.standing_bytes
    with watch:
        try:
            require_space()
            result = run(args, results)
            if watch.low:  # 已經量到的結果與安全性失敗都要留著
                result.setdefault("停止", "剩餘空間低於安全保留")
        except Stopped:
            result = {"停止": "剩餘空間低於安全保留"}
        except SafetyFailure as failure:
            result = {"安全性": [failure.rule]}
        except acceptance.UnsafePathError:
            raise
        except SystemExit as error:
            result = {"錯誤": [str(error)]}
        except Exception as error:
            import traceback
            traceback.print_exc()
            result = {"錯誤": [f"非預期的錯誤（{type(error).__name__}）"]}
        finally:
            if ground:
                ground.close()
                ground = None
    with Held(root) as held:
        if acceptance.require_own_work(root, "bench", fresh=False) != root or not held.at_path():
            raise acceptance.UnsafePathError("工作資料夾被調換，沒有寫入結果")
        with held.create("result.json") as file:
            file.write(json.dumps({"原始樣本": results, **result}, ensure_ascii=False).encode())
    return 0


def run_isolated(args: argparse.Namespace, count: int, script: str = __file__, names: Sequence[str] = OPTIONS, extra: Sequence[str] = ()) -> Dict[str, Any]:
    """每一種張數用一個新的程序與新的工作資料夾；程序結束後才刪除，Windows 上不會有開啟中的檔案。

    違反安全性、發生錯誤或中斷時保留工作資料夾，當作證據。
    """
    with acceptance.Workspace(args.temp, "bench", args.formal_storage) as space:
        environment = {name: value for name, value in os.environ.items() if name.upper() in acceptance.SYSTEM_VARIABLES}
        environment |= {name: str(space.folder / part) for name, part in SETTINGS.items()}
        options = [f"--{name.replace('_', '-')}={getattr(args, name)}" for name in names]
        options += [f"--formal-storage={path}" for path in args.formal_storage]
        reserve = acceptance.reserve_bytes(shutil.disk_usage(space.folder).total, args.reserve_gb)
        try:
            with Held(space.folder) as held:  # 量測期間一直拿住，結果也從同一個資料夾讀取
                subprocess.run([sys.executable, "-X", "utf8", str(Path(script).resolve()), "--child", f"--photos={count}", f"--reserve-bytes={reserve}", f"--standing-bytes={args.standing_bytes}", f"--parent={os.getpid()}", *options, *extra],
                               env=environment | {"PYTHONUTF8": "1"}, check=True)
                with held.open("result.json") as file:
                    result = json.loads(file.read())
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            if isinstance(error, subprocess.CalledProcessError) and error.returncode == acceptance.UNSAFE:
                raise acceptance.UnsafePathError("量測程序確認資料夾時停止，沒有量測") from error
            raise acceptance.AcceptanceError(f"量測程序沒有正常結束（{type(error).__name__}）") from error
        if problem := result.get("安全性") or result.get("錯誤"):
            raise Broken(result, problem)
        return result


class Broken(acceptance.AcceptanceError):
    """量測違反安全性或發生錯誤；result 是已經量到的內容，仍然要寫進報告。"""

    def __init__(self, result: Dict[str, Any], problem: List[str]) -> None:
        super().__init__("量測沒有通過：" + "、".join(f"{code} {rules.SAFETY[code]}" if code in rules.SAFETY else code for code in problem))
        self.result = result


def run_kept(args: argparse.Namespace, count: int, script: str = __file__, names: Sequence[str] = OPTIONS, extra: Sequence[str] = ()) -> Dict[str, Any]:
    """同 run_isolated()，但違反安全性或發生錯誤時也回傳已經量到的內容。"""
    try:
        return run_isolated(args, count, script, names, extra)
    except Broken as broken:
        print(f"✗ {broken}", file=sys.stderr)
        return broken.result


def budget(args: argparse.Namespace, scale: Any) -> acceptance.Budget:
    import load_plan
    files, photos, records = load_plan.space(scale, args.rounds + 20, int(args.photo_mb * BLOCK))
    seconds = 20 + scale.total / 100 + args.starts * 4 * (0.1 + scale.total / 30_000) + args.rounds * 5 * (0.05 + scale.total / 200_000)
    return acceptance.Budget(files, photos, records, 200_000, seconds, photos + records)


def check_space(args: argparse.Namespace, budgets: List[acceptance.Budget]) -> Dict[str, Any]:
    """每一輪的暫存資料會先刪除，所以空間看最大的一輪，時間是全部相加。紀錄檔整份替換需要的空間，從準備資料開始就一直預留。"""
    args.standing_bytes = max(budget.record_bytes for budget in budgets) // 2  # 新舊並存
    largest = max(budgets, key=lambda budget: budget.peak_bytes)
    base = acceptance.real_folder(args.temp, "測試資料夾")
    acceptance.require_separate(base, args.formal_storage)
    rows = largest._replace(seconds=sum(budget.seconds for budget in budgets), report_bytes=sum(budget.report_bytes for budget in budgets)).describe(base, args.reserve_gb)
    acceptance.show_budget(rows)
    test_disk(args, base)
    if not rows["空間足夠"]:
        raise acceptance.LowSpaceError("磁碟空間不足，沒有開始量測。請減少張數或照片大小，或換用較大的磁碟")
    return rows


def test_disk(args: argparse.Namespace, base: Path) -> str:
    """測試資料夾和正式 storage 是不是同一個磁碟區。另一顆磁碟的數字不能代表正式主機，所以 formal-host 不同時不量測。"""
    storages = args.formal_storage or [acceptance.product_folders()["storage"]]
    try:
        same = all(os.stat(storage).st_dev == os.stat(base).st_dev for storage in storages)
    except OSError:
        same = False
    if args.origin == acceptance.FORMAL_HOST and not same:
        raise acceptance.AcceptanceError("--temp 和正式 storage 不在同一個磁碟區，或無法確認：量到的不是正式 storage 的磁碟，不能用 --origin formal-host。"
                                         "程式資料夾沒有 storage 時，用 --formal-storage 指定")
    return rules.SAME_DISK if same else "另一個磁碟區，或無法確認"


def add_common_options(parser: argparse.ArgumentParser) -> None:
    acceptance.add_safety_options(parser)
    parser.add_argument("--dry-run", action="store_true", help="只預估需要的空間與時間，不量測")
    parser.add_argument("--reserve-gb", type=float, default=acceptance.MIN_RESERVE_GB, help="至少保留多少磁碟空間；只能比預設更多")
    parser.add_argument("--reserve-bytes", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--standing-bytes", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--parent", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)


def check_json(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """量測之前就確認 --json 的位置，不會量完才發現不能寫入。"""
    if args.json and os.path.lexists(args.json):
        parser.error("--json 的檔案已存在，不覆寫")
    if args.json:
        acceptance.raw_target(args.json, args.formal_storage)


def machine(args: argparse.Namespace) -> Dict[str, Any]:
    return {
        "時間": time.strftime("%Y-%m-%d %H:%M:%S %z"), "Python": platform.python_version(), "作業系統": f"{platform.system()} {platform.release()}",
        "處理器核心": os.cpu_count(), "每張新照片 MB": args.photo_mb,
        "包含": "新照片與核對時真的讀取整個檔案；授權檔與紀錄真的寫入磁碟並等待同步（fsync）",
        "不包含": "網路傳輸、縮圖、相機寫入檔案的時間；檔案剛寫入，多半由系統快取讀出",
    }


def verdict(result: Dict[str, Any]) -> Optional[Dict[str, bool]]:
    if result.get("照片", 0) < 20_000:
        return None
    ms = result["毫秒"]
    return {
        f"寫入 P95 < {WRITE_P95_MS} ms": max(ms[name]["P95"] for name in ("新照片發布", "刪除照片", "單筆補發", "單筆停用", "批次停用")) < WRITE_P95_MS,
        f"正常啟動 ≤ {STARTUP_MS} ms（以全部時間計，比額外耗時嚴格）": ms["正常啟動"]["最大"] <= STARTUP_MS,
    }


def options() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="取件授權的效能量測（只用暫存資料夾）")
    parser.add_argument("--temp", type=Path, help="空的測試資料夾；要和正式 storage 同一顆磁碟，結果才有意義")
    parser.add_argument("--photos", type=int, nargs="+", help="照片張數；省略時是 1000、5000、20000，產生報告時是 load_profiles.json 的 start_photos")
    parser.add_argument("--history", type=int, default=100_000, help="歷史取件碼筆數")
    parser.add_argument("--rounds", type=int, default=200, help="發布、核對、刪除、補發與停用各量幾次")
    parser.add_argument("--lookups", type=int, default=2000, help="取件判斷量幾次")
    parser.add_argument("--starts", type=int, help="首次遷移、正常啟動與批次停用各量幾次；省略時是 10，產生報告時是 P13 的最少樣本數")
    parser.add_argument("--photo-mb", type=float, default=8, help="每張新照片的大小")
    parser.add_argument("--json", type=Path, help="另外把完整結果存成這個檔案；已存在時不覆寫")
    parser.add_argument("--baseline-source", type=Path, help="基準版本（348003c）的 backend 資料夾；用來計算重新啟動的額外耗時")
    add_common_options(parser)
    acceptance.add_report_options(parser, "P13")
    return parser


def complete(args: argparse.Namespace) -> argparse.Namespace:
    """補上沒有指定的張數與次數。"""
    import load_plan
    data = load_plan.read()
    args.photos = args.photos or (data["start_photos"] if args.report else [1000, 5000, 20000])
    args.starts = (rules.PERFORMANCE["P13"]["min_samples"] if args.report else 10) if args.starts is None else args.starts
    return args


def main() -> int:
    parser = options()
    args = complete(parser.parse_args())
    import load_plan
    if min(*args.photos, args.rounds, args.lookups, args.starts) < 1 or args.history < 0 or args.photo_mb <= 0:
        parser.error("張數、次數與大小必須大於 0")
    if args.child:
        return child(args, measure)
    if not args.temp or not args.temp.is_dir():
        parser.error(f"必須用 --temp 指定已經存在的空資料夾：{args.temp or '沒有指定'}")
    check_json(parser, args)
    if args.report and not args.baseline_source:
        parser.error("這個工具的報告只判定重新啟動的額外耗時，需要 --baseline-source")
    if args.baseline_source:
        check_baseline(args.baseline_source)
    scales = [load_plan.start_scale(count, args.history) for count in args.photos]
    check_space(args, [budget(args, scale) for scale in scales])
    if args.dry_run:
        return 0
    title = "；".join(scale.title() for scale in scales)
    made = acceptance.Report("bench_pickup", args, title, {"每張新照片 MB": args.photo_mb, "啟動次數": args.starts, "測試磁碟": test_disk(args, args.temp)}) if args.report else None
    report: Dict[str, Any] = {"環境": machine(args), "結果": []}
    for name, value in report["環境"].items():
        print(f"{name}：{value}")
    passed_on = (*OPTIONS, "baseline_source") if args.baseline_source else OPTIONS
    failed = stopped = False
    for count in args.photos:
        result = run_kept(args, count, __file__, passed_on)
        report["結果"].append(result)
        failed |= any(name in result for name in ("安全性", "錯誤"))
        if "毫秒" not in result:
            result["毫秒"] = {name: summary(values) for name, values in result["原始樣本"].items() if values}
            print(f"\n{count:,} 張：沒有完成，以下是停止之前的樣本（單位：毫秒）")
        else:
            result["門檻"] = verdict(result)
            print(f"\n{count:,} 張（每批停用 {result['每批停用']} 張），{result['歷史取件碼']:,} 筆歷史取件碼，授權檔 {result['授權檔 MB']} MB（單位：毫秒）")
        for name, values in result["毫秒"].items():
            print(f"  {name}：" + "，".join(f"{key} {value:,}" for key, value in values.items()))
        for name, passed in (result.get("門檻") or {}).items():
            print(f"  {'符合' if passed else '超過'}：{name}")
        if "停止" in result:
            stopped = True
            print("⚠ 剩餘空間低於安全保留，不再量測其他張數", file=sys.stderr)
            break
    print("\n門檻的結果只代表執行量測的這台主機。" + ("" if failed or not acceptance.cleaned() else "暫存資料已刪除。"))
    if args.json:
        acceptance.save_raw(args.json, report, args.formal_storage)
    if made:
        import bench_report
        code = bench_report.save(made, args, [bench_report.alone(scale, result) for scale, result in zip(scales, report["結果"])], ("P13",))
        return acceptance.FAILED if failed else acceptance.NO_SPACE if stopped and code != acceptance.FAILED else code
    return acceptance.FAILED if failed else acceptance.NO_SPACE if stopped else 0


if __name__ == "__main__":
    sys.exit(acceptance.run(main))
