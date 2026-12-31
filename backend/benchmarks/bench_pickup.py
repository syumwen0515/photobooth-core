"""取件授權的效能量測。只使用自己建立的暫存資料夾，結束後刪除；不讀取正式的照片、設定、取件碼或憑證，不必停止服務。

用法與結果的看法見同資料夾的 README.md。在 backend 資料夾執行：
    python benchmarks/bench_pickup.py --temp <正式 storage 所在磁碟上的資料夾>
"""

import argparse
import asyncio
import json
import logging
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

BACKEND = Path(__file__).resolve().parents[1]
SETTINGS = {"PB_TEST_STORAGE_DIR": "storage", "MFA_SECRETS_DIR": "private", "LOG_DIR": "logs", "BACKUP_WORK_DIR": "backup_work"}
# 量測程序只拿到這些環境變數：正式服務的設定與憑證不會傳進去
SYSTEM_VARIABLES = {
    "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "USERNAME",
    "USERDOMAIN", "USER", "LANG", "LC_ALL", "LOCALAPPDATA", "APPDATA", "VIRTUAL_ENV", "PYTHONUTF8", "PYTHONIOENCODING",
}
WRITE_P95_MS, STARTUP_MS = 150, 2000  # 使用者核定的正式主機門檻（20,000 張）
CODE_LETTERS = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
BLOCK = 1024 * 1024
OPTIONS = ("history", "rounds", "lookups", "starts", "photo_mb")


def summary(values: List[float]) -> Dict[str, float]:
    """最近秩百分位數；樣本少時高百分位數就是最大值。"""
    ordered = sorted(values)
    at = {f"P{percent}": ordered[max(0, math.ceil(len(ordered) * percent / 100) - 1)] for percent in (50, 95, 99)}
    return {"樣本": len(ordered), **{name: round(value, 3) for name, value in at.items()}, "最大": round(ordered[-1], 3)}


def timed(call: Callable[[], Any]) -> float:
    start = time.perf_counter()
    call()
    return (time.perf_counter() - start) * 1000


def code_of(index: int) -> str:
    """不重複、分散的六碼取件碼。"""
    index, code = index * 7919 + 1, ""
    for _ in range(6):
        index, rest = divmod(index, len(CODE_LETTERS))
        code += CODE_LETTERS[rest]
    return code


def photo_name(start: int, index: int) -> str:
    return f"{start + index:013d}_p{index}.jpg"


def measure(args: argparse.Namespace) -> Dict[str, Any]:
    """在子程序執行；環境變數已經指向暫存資料夾。"""
    sys.path.insert(0, str(BACKEND))
    logging.disable(logging.WARNING)  # 每次模擬升級都會提醒一次
    from app import config

    root = Path(os.environ["PB_TEST_STORAGE_DIR"]).parent
    for path in (config.STORAGE_DIR, config.INCOMING_DIR, config.PHOTO_CODES_FILE, config.PICKUP_ACCESS_FILE, config.MFA_SECRETS_DIR):
        if not path.resolve().is_relative_to(root.resolve()):
            raise SystemExit(f"資料夾沒有隔離，停止量測：{path}")
    config.create_storage_dirs()
    from app import app_state  # noqa: F401  其他模組要先照這個順序載入
    from app import master_key, photo_library, pickup_access, pickup_codes, pickup_data, pickup_records

    count, content = args.photos[0], os.urandom(int(args.photo_mb * BLOCK))
    names = [photo_name(1_700_000_000_000, index) for index in range(count)]
    for name in names:
        (config.INCOMING_DIR / name).write_bytes(b"x")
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
            path.unlink(missing_ok=True)
        config.PHOTO_CODES_FILE.write_text(old_codes, encoding="utf-8")
        return timed(boot)

    results = {"首次遷移的啟動": [first_boot() for _ in range(args.starts)]}
    pickup_access.confirm_upgrade(pickup_access.status()["upgrade"]["token"], {"until": None})  # 遷移後既有照片先暫停，等 admin 確認
    if len(pickup_codes.code_by_file) != count or not all(pickup_access.locate(code_of(index)) for index in (0, count - 1)):
        raise SystemExit("首次遷移的結果不正確，量測沒有意義")
    ledger = pickup_access._ledger  # 歷史取件碼填到指定筆數，模擬長期使用
    ledger = ledger.with_entries([(f"{index:032x}", pickup_records.ENDED, f"{index:032x}", f"{index:064x}")
                                  for index in range(args.history - len(ledger.entries))])
    pickup_records.write_ledger(ledger)
    results["正常啟動"] = [timed(boot) for _ in range(args.starts)]

    new = [photo_name(1_800_000_000_000, index) for index in range(args.rounds)]
    publish: List[float] = []
    for name in new:
        (config.INCOMING_DIR / name).write_bytes(content)
        publish.append(timed(lambda: pickup_codes.issue_code(name)))
    results["新照片發布"] = publish

    codes = [pickup_codes.code_by_file[name] for name in new]
    results["取件判斷"] = [timed(lambda: pickup_access.locate(code_of(index % count))) for index in range(args.lookups)]
    recheck: List[float] = []
    for name, code in zip(new, codes):  # 內容相同、檔案資訊不同（例如備份軟體動過）：客人來取件時核對那一張
        path = config.INCOMING_DIR / name
        moved = path.stat().st_mtime_ns + BLOCK * 1000
        os.utime(path, ns=(moved, moved))
        recheck.append(timed(lambda: pickup_access.check_now(code)))
        if pickup_access.locate(code) != path:
            raise SystemExit("核對內容後仍不能取件，量測沒有意義")
    results["檔案變動後的取件核對"] = recheck
    results["刪除照片"] = [timed(lambda: photo_library.delete_photos([config.INCOMING_DIR / name])) for name in new]
    single = min(args.rounds, count // 2)

    def version(name: str) -> str:
        return pickup_access.photo_state(name)["pickup_version"]

    def revoke(targets: Dict[str, str]) -> None:
        result = pickup_access.revoke(targets)
        if result.problem or result.revoked != len(targets):  # 沒有真的寫入磁碟的時間不能算進去
            raise SystemExit(f"停用沒有完成，量測沒有意義：{result.problem or result}")

    results["單筆補發"] = [timed(lambda: pickup_codes.reissue(name, version(name), False)) for name in names[:single]]
    results["單筆停用"] = [timed(lambda: revoke({name: version(name)})) for name in names[:single]]
    size, batches = min(config.PICKUP_REVOKE_MAX, max(1, (count - single) // args.starts)), []
    for start in range(single, count, size)[:args.starts]:
        targets = {name: version(name) for name in names[start:start + size]}
        batches.append(timed(lambda: revoke(targets)))
        if any(pickup_access.locate(code_of(index)) for index in range(start, start + len(targets))):
            raise SystemExit("批次停用後仍能取件，量測沒有意義")
    results["批次停用"] = batches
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
        (config.INCOMING_DIR / name).write_bytes(content)
        await loop.run_in_executor(None, pickup_codes.issue_code, name)
    stopped = True
    await beating
    return delays


def run_isolated(args: argparse.Namespace, count: int, script: str = __file__, names: Sequence[str] = OPTIONS) -> Dict[str, Any]:
    """每一種張數用一個新的程序與新的暫存資料夾；程序結束後才刪除，Windows 上不會有開啟中的檔案。"""
    folder = Path(tempfile.mkdtemp(prefix="photobooth-bench-", dir=args.temp)).resolve()
    try:
        environment = {name: value for name, value in os.environ.items() if name.upper() in SYSTEM_VARIABLES}
        environment |= {name: str(folder / part) for name, part in SETTINGS.items()}
        options = [f"--{name.replace('_', '-')}={getattr(args, name)}" for name in names]
        subprocess.run([sys.executable, str(Path(script).resolve()), "--child", f"--photos={count}", *options],
                       env=environment | {"PYTHONUTF8": "1"}, check=True)
        return json.loads((folder / "result.json").read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            print(f"⚠ 暫存資料夾沒有刪除乾淨，請手動刪除：{folder}", file=sys.stderr)


def machine(args: argparse.Namespace) -> Dict[str, Any]:
    return {
        "時間": time.strftime("%Y-%m-%d %H:%M:%S %z"), "Python": platform.python_version(), "作業系統": platform.platform(),
        "處理器核心": os.cpu_count(), "每張新照片 MB": args.photo_mb,
        "包含": "新照片與核對時真的讀取整個檔案；授權檔與紀錄真的寫入磁碟並等待同步（fsync）",
        "不包含": "網路傳輸、縮圖、相機寫入檔案的時間；檔案剛寫入，多半由系統快取讀出",
    }


def verdict(result: Dict[str, Any]) -> Optional[Dict[str, bool]]:
    if result["照片"] < 20_000:
        return None
    ms = result["毫秒"]
    return {
        f"寫入 P95 < {WRITE_P95_MS} ms": max(ms[name]["P95"] for name in ("新照片發布", "刪除照片", "單筆補發", "單筆停用", "批次停用")) < WRITE_P95_MS,
        f"正常啟動 ≤ {STARTUP_MS} ms（以全部時間計，比額外耗時嚴格）": ms["正常啟動"]["最大"] <= STARTUP_MS,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="取件授權的效能量測（只用暫存資料夾）")
    parser.add_argument("--temp", type=Path, help="暫存資料夾建立在哪裡；要和正式 storage 同一顆磁碟，結果才有意義")
    parser.add_argument("--photos", type=int, nargs="+", default=[1000, 5000, 20000], help="照片張數")
    parser.add_argument("--history", type=int, default=100_000, help="歷史取件碼筆數")
    parser.add_argument("--rounds", type=int, default=200, help="發布、核對、刪除、補發與停用各量幾次")
    parser.add_argument("--lookups", type=int, default=2000, help="取件判斷量幾次")
    parser.add_argument("--starts", type=int, default=10, help="首次遷移、正常啟動與批次停用各量幾次")
    parser.add_argument("--photo-mb", type=float, default=8, help="每張新照片的大小")
    parser.add_argument("--json", type=Path, help="另外把完整結果存成這個檔案；已存在時不覆寫")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if min(*args.photos, args.rounds, args.lookups, args.starts) < 1 or args.history < 0 or args.photo_mb <= 0:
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
        result = run_isolated(args, count)
        result["門檻"] = verdict(result)
        report["結果"].append(result)
        print(f"\n{count:,} 張（每批停用 {result['每批停用']} 張），{result['歷史取件碼']:,} 筆歷史取件碼，授權檔 {result['授權檔 MB']} MB（單位：毫秒）")
        for name, values in result["毫秒"].items():
            print(f"  {name}：" + "，".join(f"{key} {value:,}" for key, value in values.items()))
        for name, passed in (result["門檻"] or {}).items():
            print(f"  {'符合' if passed else '超過'}：{name}")
    print("\n門檻的結果只代表執行量測的這台主機。暫存資料已刪除。")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
