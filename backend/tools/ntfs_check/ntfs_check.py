"""驗證「改寫預先配置的檔案」在 Windows NTFS 上是否比「建立新檔案再替換」可靠（N1 到 N6、N8）。操作手冊：docs/ntfs-check.md。

    python tools/ntfs_check/ntfs_check.py                 只說明會做什麼，不寫入
    python tools/ntfs_check/ntfs_check.py prepare …       建立專用的測試 VHDX
    python tools/ntfs_check/ntfs_check.py run …           在那個 VHDX 上執行
    python tools/ntfs_check/ntfs_check.py cleanup …       卸載並刪除；中途中斷之後也用它
    python tools/ntfs_check/ntfs_check.py simulate …      在任何系統試跑不會寫滿磁碟的項目；不是 Windows 實測

所有寫入都在工具自己建立的虛擬磁碟裡。目標不是那一個磁碟時立刻停止。實體斷電（N7）不在這個工具裡。
"""

import argparse
import contextlib
import errno
import hashlib
import json
import os
import platform
import queue
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
sys.path.insert(0, str(HERE))  # 嵌入版 Python 不會自己加入這個資料夾
import emergency_format as fmt  # noqa: E402

WINDOWS = os.name == "nt"
if WINDOWS:
    import ntfs_windows as win  # noqa: E402

MIB = 1024 * 1024
LABEL = "PBNTFSTEST"
VHDX_NAME, STATE_NAME, MARKER_NAME = "photobooth-ntfs-test.vhdx", "ntfs-check-state.json", "photobooth-ntfs-test.json"
DEFAULT_MIB, MIN_MIB, MAX_MIB = 1024, 64, 4096
HOST_RESERVE = 5 * 1024 * MIB  # 宿主機磁碟在整個過程中至少保留這麼多

PASS, FAIL, NOT_RUN = "通過", "失敗", "尚未執行"
REAL, SIMULATED = "Windows NTFS 實測（虛擬磁碟）", "模擬（不是 Windows NTFS 實測）"
ITEMS = {"N1": "空間配置", "N2": "磁碟已滿", "N3": "檔案占用與防毒環境", "N4": "檔案權限", "N5": "陰影複製與 BitLocker",
         "N6": "程序中斷", "N8": "寫入與同步的時間"}
ASSUMPTIONS = [
    "實體 SSD 在同步完成後斷電，內容仍然存在（N7，PR V-B）",
    "讀回核對可能由快取提供，不能證明內容已經在儲存裝置上",
    "虛擬磁碟的時間與錯誤代碼和實體磁碟相同",
    "正式主機的防毒設定、服務帳號與磁碟組態得到相同結果",
]
EVIDENCE = ("格式原型測試", "Linux 模擬", "Windows NTFS 實測", "Windows 正式服務環境", "實體 SSD 斷電測試")


class Refused(RuntimeError):
    """環境或目標不符合安全條件；沒有寫入，或已經停止寫入。"""


# ── 安全條件 ──

def production_signs(backend: Path = BACKEND, environment: Optional[Dict[str, str]] = None, services: Optional[List[str]] = None) -> List[str]:
    """看起來是正式主機或有正式資料的理由；只要有一項就拒絕。"""
    environment = dict(os.environ) if environment is None else environment
    signs = []
    if environment.get("PRODUCTION_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        signs.append("環境變數 PRODUCTION_MODE 已經開啟")
    storage = backend / "storage"
    if any((storage / name).exists() for name in ("accounts.json", "pickup_access.json", "photo_codes.json")):
        signs.append("這份程式的 storage 裡已經有資料")
    if (backend / ".photobooth-secrets").exists():
        signs.append("這份程式旁邊已經有受保護資料夾")
    if services:
        signs.append("這台電腦安裝了 photobooth 服務")
    return signs


def refuse_production() -> None:
    if signs := production_signs(services=win.product_services() if WINDOWS else None):
        raise Refused("這台電腦可能是正式主機，沒有執行：" + "；".join(signs))


def require_windows_admin(confirmed: bool) -> None:
    if not confirmed:
        raise Refused("沒有執行。確定這是專用、可以拋棄的測試環境後，加上 --disposable-test-machine")
    if not WINDOWS:
        raise Refused("只能在 Windows 執行。其他系統請用 simulate，結果不能代替 Windows 實測")
    if not win.is_admin():
        raise Refused("建立與卸載虛擬磁碟需要系統管理員權限。請用系統管理員身分開啟命令提示字元")
    refuse_production()


def require_room(folder: Path, needed: int) -> None:
    free = shutil.disk_usage(folder).free
    if free - needed < HOST_RESERVE:
        raise Refused(f"宿主機磁碟空間不足：要先保留 {HOST_RESERVE // MIB} MB，另外需要 {needed // MIB} MB，目前只有 {free // MIB} MB")


def inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def read_state(work: Path) -> Dict[str, Any]:
    try:
        state = json.loads((work / STATE_NAME).read_text(encoding="utf-8"))
        if state["tool"] != "photobooth-ntfs-check" or len(state["token"]) != 32 or type(state["mib"]) is not int \
                or not (len(state["letter"]) == 1 and "D" <= state["letter"] <= "Z"):
            raise ValueError
        return state
    except FileNotFoundError:
        raise Refused(f"{work} 沒有這個工具建立的紀錄。請先執行 prepare") from None
    except (KeyError, TypeError, ValueError):
        raise Refused("工具的紀錄不正確，沒有執行任何動作") from None


def target_problem(state: Dict[str, Any], vhdx: Path, volume: Dict[str, Any], disk: Dict[str, Any], marker: Optional[Dict[str, Any]],
                   protected: List[str]) -> Optional[str]:
    """目標是不是工具建立的那一個虛擬磁碟；每一項都要符合。"""
    size = state["mib"] * MIB
    if state["letter"] in protected:
        return "目標是系統、程式、暫存或工作資料夾所在的磁碟"
    if disk.get("boot") or disk.get("system"):
        return "目標是開機或系統磁碟"
    if disk.get("bus") not in ("File Backed Virtual", "15"):
        return "目標不是虛擬磁碟"
    if os.path.normcase(str(disk.get("location") or "")) != os.path.normcase(str(vhdx)):
        return "目標不是這個工具建立的虛擬磁碟檔"
    if disk.get("size") != size or volume["total"] > size:
        return "目標的容量和建立時不同"
    if volume["file_system"] != "NTFS" or volume["label"] != LABEL:
        return "目標的檔案系統或名稱不正確"
    if not marker or marker.get("token") != state["token"]:
        return "目標沒有這一次建立的標記"
    return None


class Target:
    """已經核對過的測試磁碟。每個項目開始之前、寫滿之前都重新核對。"""

    def __init__(self, work: Path) -> None:
        self.work, self.state, self.vhdx = work, read_state(work), work / VHDX_NAME
        self.letter = self.state["letter"]
        self.root = Path(f"{self.letter}:\\")
        self.volume = self.check()
        self.folder = self.root / f"test-{secrets.token_hex(4)}"
        self.folder.mkdir()

    def check(self) -> Dict[str, Any]:
        protected = {str(Path(path).resolve())[0].upper() for path in (sys.executable, tempfile.gettempdir(), Path.cwd(), BACKEND, self.work)}
        try:
            volume, disk = win.volume(self.letter), win.disk(self.letter)
            marker = json.loads((self.root / MARKER_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise Refused(f"無法確認測試磁碟，已經停止：{exc}") from exc
        if problem := target_problem(self.state, self.vhdx, volume, disk or {}, marker, sorted(protected | {win.system_drive()})):
            raise Refused(f"{problem}，已經停止")
        if hasattr(self, "volume") and volume["serial"] != self.volume["serial"]:
            raise Refused("測試磁碟在途中換過，已經停止")
        require_room(self.work, 0)
        return volume | {"disk": {name: disk[name] for name in ("bus", "size", "style")}}

    def quick_check(self) -> None:
        try:
            if win.volume(self.letter)["serial"] == self.volume["serial"]:
                return
        except OSError:
            pass
        raise Refused("測試磁碟在途中不見或換過，已經停止")


# ── 檔案 ──

class Handle:
    """保持開啟的固定大小檔案。Windows 的 os.fsync 會呼叫 FlushFileBuffers。"""

    def __init__(self, path: Path) -> None:
        self.fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0))
        self.written = self.returned = self.synced = 0

    def seek(self, offset: int) -> None:
        os.lseek(self.fd, offset, os.SEEK_SET)

    def write(self, data: bytes) -> int:
        count = os.write(self.fd, data)
        self.written += count
        return count

    def read(self, length: int) -> bytes:
        data = os.read(self.fd, length)
        self.returned += len(data)
        return data

    def sync(self) -> None:
        os.fsync(self.fd)
        self.synced += 1

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self) -> "Handle":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


GENERATION, STORE_ID = b"ntfs-check-gener", b"ntfscheck"[:8]


def create(path: Path) -> None:
    with open(path, "xb") as target:
        target.write(fmt.new_file(GENERATION, STORE_ID, bytes(16), os.urandom(fmt.FILE_BYTES)))
        target.flush()
        os.fsync(target.fileno())


def replace_file(path: Path, content: bytes) -> None:
    """產品目前的做法：寫入新檔案、同步，再替換。"""
    temporary = path.with_name(path.name + ".tmp")
    try:
        with open(temporary, "wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


def code_of(exc: OSError) -> str:
    code = getattr(exc, "winerror", None)
    return f"Windows 錯誤 {code}" if code else errno.errorcode.get(exc.errno, type(exc).__name__) if exc.errno else type(exc).__name__


def pending_for(seq: int) -> fmt.Pending:
    """由操作版本決定內容，中斷之後可以核對讀到的是不是那一次寫入的。"""
    count = (1, 200, 500, 1700)[seq % 4]
    return fmt.Pending({hashlib.sha256(f"{seq}:{number}".encode()).digest()[:8]: fmt.Revoked() for number in range(count)})


def areas_of(content: bytes) -> Tuple[Any, ...]:
    return tuple(fmt.decode_area(content[at:at + fmt.AREA_BYTES]) for at in fmt.AREA_OFFSETS)


def expected(area: Any) -> bool:
    """這一區的內容就是那個版本寫入的內容；第一次建立的兩區是空的。"""
    return isinstance(area, fmt.Area) and (area.kind == fmt.CLEARED and area.seq <= 2 or area.pending == pending_for(area.seq))


class Tries:
    """一組寫入的次數、長度與錯誤。"""

    def __init__(self, method: str, reads: bool = True) -> None:
        self.method, self.reads, self.done, self.errors = method, reads, 0, Counter()  # reads：有沒有讀回核對
        self.written = self.returned = self.synced = 0

    def attempt(self, act: Callable[[], None]) -> bool:
        try:
            act()
            self.done += 1
            return True
        except OSError as exc:
            self.errors[code_of(exc)] += 1
            return False

    def add(self, handle: Handle) -> None:
        self.written, self.returned, self.synced = self.written + handle.written, self.returned + handle.returned, self.synced + handle.synced

    def report(self) -> Dict[str, Any]:
        failed = sum(self.errors.values())
        return {"方式": self.method, "樣本數": self.done + failed, "成功": self.done, "失敗": failed, "錯誤": dict(self.errors),
                "寫入位元組": self.written, "讀回位元組": self.returned if self.reads else None, "同步成功": self.synced}


def rewrite(path: Path, times: int, *, reopen: bool = False, handle: Optional[Handle] = None) -> Tries:
    """就地改寫兩區：每次寫入、同步並整塊讀回核對。"""
    tries = Tries("就地改寫（每次重新開啟）" if reopen else "就地改寫（保持開啟）")
    shared = None if reopen else handle or Handle(path)
    before = (shared.written, shared.returned, shared.synced) if shared else (0, 0, 0)

    def write(opened: Handle) -> None:
        journal = fmt.Journal(opened, GENERATION, STORE_ID, bytes(16))
        journal.note(pending_for(journal.seq + 1), journal.seq + 1, 0)

    def once() -> None:
        if shared:
            write(shared)
        else:
            with Handle(path) as opened:
                try:
                    write(opened)
                finally:
                    tries.add(opened)

    for _ in range(times):
        tries.attempt(once)
    if shared:
        tries.add(shared)
        tries.written, tries.returned, tries.synced = (now - start for now, start in zip((tries.written, tries.returned, tries.synced), before))
        if handle is None:
            shared.close()
    return tries


def replacing(path: Path, times: int, size: int) -> Tries:
    """沒有讀回核對；寫入與同步只計算替換成功的。"""
    tries = Tries(f"建立新檔案再替換（{size} 位元組）", reads=False)
    for _ in range(times):
        if tries.attempt(lambda: replace_file(path, os.urandom(size))):
            tries.written, tries.synced = tries.written + size, tries.synced + 1
    return tries


def intact(path: Path) -> bool:
    content = path.read_bytes()
    found = areas_of(content)
    newest, problems = fmt.latest_area(found, GENERATION)
    return len(content) == fmt.FILE_BYTES and newest is not None and not problems and all(map(expected, found))


def result(item: str, name: str, status: str, evidence: str, detail: str = "", **data: Any) -> Dict[str, Any]:
    return {"type": "result", "item": item, "check": name, "status": status, "evidence": evidence if status != NOT_RUN else None, "detail": detail, **data}


# ── 各項目 ──

class Checks:
    """evidence 說明結果屬於哪一種證據。target 是 None 時是模擬：不寫滿磁碟，也沒有 Windows 專屬項目。"""

    def __init__(self, folder: Path, evidence: str, args: argparse.Namespace, target: Optional[Target] = None) -> None:
        self.folder, self.evidence, self.args, self.target = folder, evidence, args, target
        self.path = folder / "emergency.bin"

    def _result(self, item: str, name: str, passed: Optional[bool], detail: str = "", **data: Any) -> Dict[str, Any]:
        return result(item, name, NOT_RUN if passed is None else PASS if passed else FAIL, self.evidence, detail, **data)

    def _fresh(self) -> None:
        self.path.unlink(missing_ok=True)
        create(self.path)

    def n1(self) -> List[Dict[str, Any]]:
        self._fresh()
        if not self.target:
            return [self._result("N1", "實際配置的空間", None, "只有 Windows NTFS 有壓縮、加密與稀疏屬性可以核對")]
        flags, size = win.attributes(self.path), win.allocated(self.path)
        special = flags & (win.COMPRESSED | win.SPARSE | win.ENCRYPTED | win.REPARSE)
        found = [self._result("N1", "實際配置的空間", size >= fmt.FILE_BYTES and not special, allocated=size, size=self.path.stat().st_size, special_attributes=special)]
        packed = self.folder / "compressed.bin"  # 對照組：壓縮的檔案一定要看得出來
        packed.write_bytes(bytes(fmt.FILE_BYTES))
        done = subprocess.run(["compact", "/c", str(packed)], capture_output=True)
        seen = bool(win.attributes(packed) & win.COMPRESSED) and win.allocated(packed) < fmt.FILE_BYTES
        found.append(self._result("N1", "看得出被壓縮的檔案", None if done.returncode else seen, "無法在測試磁碟建立壓縮檔案" if done.returncode else "",
                                  allocated=win.allocated(packed)))
        packed.unlink()
        return found

    @contextlib.contextmanager
    def _full(self):
        """寫滿測試磁碟；結束時一定刪除填充檔。總量不會超過虛擬磁碟的大小。"""
        assert self.target
        self.target.check()
        limit, written, number = self.target.state["mib"] * MIB, 0, 0
        filler = self.folder / "filler"
        filler.mkdir()
        try:
            for size in (MIB, 64 * 1024, 4096, 512):
                refused = 0
                while refused < 3:  # 連續被拒絕三次，才換更小的檔案
                    self.target.quick_check() if number % 64 == 0 else None
                    number += 1
                    if written + size > limit:
                        raise Refused("填充量已經到達虛擬磁碟的大小，仍然沒有寫滿，已經停止")
                    try:
                        with open(filler / f"{number}", "xb") as target:
                            for _ in range(64 if size == MIB else 1):
                                target.write(os.urandom(size))
                                written += size
                                if written > limit:
                                    raise Refused("填充量超過虛擬磁碟的大小，已經停止")
                            target.flush()
                            os.fsync(target.fileno())
                        refused = 0
                    except OSError as exc:
                        if exc.errno != errno.ENOSPC and getattr(exc, "winerror", None) != 112:
                            raise
                        refused += 1
            yield {"填充位元組": written, "剩餘位元組": shutil.disk_usage(self.folder).free}
        finally:
            shutil.rmtree(filler, ignore_errors=True)

    def n2(self) -> List[Dict[str, Any]]:
        if not self.target:
            return [self._result("N2", "磁碟已滿時的寫入", None, "模擬不會寫滿任何磁碟")]
        self._fresh()
        normal, times = self.folder / "normal.json", self.args.samples
        before = replacing(normal, 10, 65536)
        with Handle(self.path) as handle, self._full() as space:
            replaced = replacing(normal, times, 65536)
            small = replacing(normal, times, 4096)
            kept = rewrite(self.path, times, handle=handle)
            opened = rewrite(self.path, times, reopen=True)
            good = intact(self.path)
        later = replacing(normal, 10, 65536)
        proved = before.done == later.done == 10 and not replaced.done
        found = [self._result("N2", "磁碟真的已滿，而且替換檔案會失敗", proved, "" if proved else "替換沒有全部失敗，這次不能證明磁碟已滿的差別", space=space,
                              tries=[before.report(), replaced.report(), small.report(), later.report()])]
        ok = proved and good and not kept.errors and not opened.errors
        return found + [self._result("N2", "磁碟已滿時就地改寫", ok if proved else None, readback=good, tries=[kept.report(), opened.report()])]

    def n3(self) -> List[Dict[str, Any]]:
        if not self.target:
            return [self._result("N3", name, None, "只有 Windows 有檔案共用模式") for name in ("其他程式占用檔案", "防毒掃描")]
        rows, kept_good, never_mixed = [], True, True
        for name, share in (("讀取、寫入、刪除都共用", 7), ("讀取與寫入共用", 3), ("只共用讀取", 1), ("完全不共用", 0)):
            self._fresh()
            with Handle(self.path) as handle, holding(self.path, share) as held:
                tries = rewrite(self.path, 20, handle=handle)
            kept_good &= not tries.errors and intact(self.path)
            rows.append({"占用方式": name, "順序": "應急紀錄先開啟", "占用程式": held, **tries.report()})
            with holding(self.path, share) as held:
                opened = rewrite(self.path, 20, reopen=True)
                replaced = replacing(self.folder / "unused.json", 0, fmt.FILE_BYTES)
                replaced.attempt(lambda: replace_file(self.path, self.path.read_bytes()))
            never_mixed &= intact(self.path)
            rows += [{"占用方式": name, "順序": "占用程式先開啟", "占用程式": held, **tries.report()} for tries in (opened, replaced)]
        self._fresh()
        with Handle(self.path) as handle, holding(self.path, 7, lock=True) as held:
            locked = rewrite(self.path, 20, handle=handle)
        never_mixed &= intact(self.path)
        rows.append({"占用方式": "鎖住檔案內容", "順序": "應急紀錄先開啟", "占用程式": held, **locked.report()})
        return [self._result("N3", "先開啟應急紀錄，其他程式再開啟", kept_good, tries=rows),
                self._result("N3", "寫入被拒絕時沒有混合內容", never_mixed, "占用程式先開啟或鎖住內容時，失敗的次數在上一項"), self._scan()]

    def _scan(self) -> Dict[str, Any]:
        status, program = win.defender(), win.scanner()
        if not status.get("real_time") or program is None:
            return self._result("N3", "防毒掃描", None, "這個環境沒有開啟 Defender 即時保護；工具不會改變防毒設定", defender=status)
        self._fresh()
        with Handle(self.path) as handle, subprocess.Popen([str(program), "-Scan", "-ScanType", "3", "-File", str(self.path), "-DisableRemediation"],
                                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as scan:
            total, rounds = Tries("就地改寫（掃描期間）"), 0
            while rounds < 5 or scan.poll() is None and rounds < 500:
                part = rewrite(self.path, 20, handle=handle)
                total.done, rounds = total.done + part.done, rounds + 1
                total.errors += part.errors
        return self._result("N3", "防毒掃描", not total.errors and intact(self.path), defender=status, scan_exit=scan.returncode, tries=[total.report()])

    def n4(self) -> List[Dict[str, Any]]:
        names = ("目前帳號與資料夾權限", "其他一般帳號不能讀取")
        if not self.target:
            return [self._result("N4", name, None, "只有 Windows 有這些權限") for name in names]
        sys.path.insert(0, str(BACKEND))
        from app import windows_acl  # 和產品相同的權限與檢查；只使用，不修改
        private = self.target.root / "private"
        if not private.exists():
            windows_acl.create_private_directory(private)
        path = private / "emergency.bin"
        path.unlink(missing_ok=True)
        create(path)
        tries = rewrite(path, 20)
        problems = [windows_acl.problem(private, directory=True), windows_acl.problem(path, directory=False)]
        found = [self._result("N4", names[0], not any(problems) and not tries.errors and intact(path), "；".join(filter(None, problems)), tries=[tries.report()])]
        denied = self.args.denied_report
        if denied is None:
            return found + [self._result("N4", names[1], None, "要用另一個一般帳號執行 denied，再以 --denied-report 帶入，見操作手冊")]
        data = json.loads(denied.read_text(encoding="utf-8-sig"))
        if data.get("token") != self.target.state["token"]:
            return found + [self._result("N4", names[1], None, "另一個帳號的結果不是這一個測試磁碟的")]
        return found + [self._result("N4", names[1], data["result"] == "denied" and not data["same_account_rights"], account_kind=data["kind"], outcome=data["result"])]

    def n5(self) -> List[Dict[str, Any]]:
        if not self.target:
            return [self._result("N5", name, None, "只有 Windows 有這項功能") for name in ("陰影複製", "BitLocker")]
        return [self._shadow(), self._bitlocker()]

    def _rewrite_when_full(self) -> Tuple[bool, List[Tries], Dict[str, int]]:
        self._fresh()
        with Handle(self.path) as handle, self._full() as space:
            replaced = replacing(self.folder / "normal.json", 10, 65536)
            tries = [replaced, rewrite(self.path, self.args.samples, handle=handle), rewrite(self.path, self.args.samples, reopen=True)]
            good = intact(self.path)
        return good and not replaced.done and not tries[1].errors and not tries[2].errors, tries, space

    def _shadow(self) -> Dict[str, Any]:
        assert self.target
        self._fresh()
        try:
            shadow = win.create_shadow(self.target.letter)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return self._result("N5", "陰影複製", None, f"無法在測試磁碟建立陰影複製（{type(exc).__name__}）")
        try:
            with Handle(self.path) as handle:
                first = rewrite(self.path, self.args.samples, handle=handle)
            ok, tries, space = self._rewrite_when_full()
            kept = win.shadow_exists(shadow)
        finally:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                win.delete_shadow(shadow)
        return self._result("N5", "陰影複製", ok and not first.errors, "" if kept else "磁碟寫滿之後，Windows 已經自行刪除陰影複製",
                            shadow_kept=kept, space=space, tries=[item.report() for item in (first, *tries)])

    def _bitlocker(self) -> Dict[str, Any]:
        assert self.target
        status = win.bitlocker(self.target.letter)
        if status != "On":
            return self._result("N5", "BitLocker", None, "測試磁碟沒有啟用 BitLocker；工具不會自己啟用，見操作手冊", bitlocker=status)
        ok, tries, space = self._rewrite_when_full()
        return self._result("N5", "BitLocker", ok, bitlocker=status, space=space, tries=[item.report() for item in tries])

    def n6(self) -> List[Dict[str, Any]]:
        self._fresh()
        rng, seen, acknowledged, useful, tried = random.Random(6), Counter(), 2, 0, 0
        while useful < self.args.kills and tried < self.args.kills * 3:  # 還沒寫入就結束的不算樣本
            if self.target and tried % 100 == 0:
                self.target.quick_check()
            tried += 1
            last = kill_writer(self.path, rng.uniform(0, 0.03))
            useful, acknowledged = useful + bool(last), max(acknowledged, last)
            content = self.path.read_bytes()
            found = areas_of(content)
            newest, problems = fmt.latest_area(found, GENERATION)
            if len(content) != fmt.FILE_BYTES or newest is None or newest.seq < acknowledged:
                seen["遺失已經確認的寫入"] += 1
            elif not expected(newest):
                seen["採用了不正確的內容"] += 1
            elif problems:
                seen["寫到一半，判定為不完整"] += 1
            else:
                seen["兩區都完整"] += 1
            if newest is None:
                self._fresh()
                acknowledged = 2
        bad, enough = seen["遺失已經確認的寫入"] + seen["採用了不正確的內容"], useful == self.args.kills
        return [self._result("N6", "寫入中結束程序", not bad and enough, "" if enough else "有寫入的樣本不足",
                             samples=useful, killed_before_writing=tried - useful, outcomes=dict(seen))]

    def n8(self) -> List[Dict[str, Any]]:
        self._fresh()
        rows, normal = [], self.folder / "normal.bin"
        with Handle(self.path) as handle:
            for size in (4096, 8192, 16384, 28672):
                took: Dict[str, List[float]] = {"就地改寫加同步": [], "讀回核對": [], "建立新檔案再替換": []}
                for number in range(self.args.timings):
                    data, at = os.urandom(size), fmt.AREA_OFFSETS[number % 2]
                    started = time.perf_counter()
                    fmt.write_at(handle, at, data)
                    handle.sync()
                    synced = time.perf_counter()
                    if fmt.read_at(handle, at, size) != data:
                        raise OSError("讀回的內容和寫入的不同")
                    took["讀回核對"].append(time.perf_counter() - synced)
                    took["就地改寫加同步"].append(synced - started)
                    if number < self.args.timings // 5:
                        started = time.perf_counter()
                        replace_file(normal, data)
                        took["建立新檔案再替換"].append(time.perf_counter() - started)
                rows += [{"方式": name, "位元組": size, **percentiles(values)} for name, values in took.items()]
        return [self._result("N8", "寫入與同步的時間", True, "只記錄，沒有設定門檻；通過只代表每一次寫入與讀回都成功", timings_ms=rows)]


def percentiles(seconds: List[float]) -> Dict[str, Any]:
    values = sorted(value * 1000 for value in seconds)
    at = {name: round(values[max(0, -(-len(values) * part // 100) - 1)], 3) for name, part in (("P50", 50), ("P95", 95), ("P99", 99))}
    return {"樣本數": len(values), **at, "最大值": round(values[-1], 3)}


# ── 工具自己的子程序 ──

def child(*arguments: str) -> "subprocess.Popen[str]":
    return subprocess.Popen([sys.executable, str(HERE / "ntfs_check.py"), *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="ascii")


@contextlib.contextmanager
def holding(path: Path, share: int, lock: bool = False):
    """另一個程式以指定方式開啟檔案；回傳它有沒有開啟成功。"""
    process = child("_hold", str(path), str(share), *(["--lock"] if lock else []))
    try:
        yield process.stdout.readline().strip()
    finally:
        process.kill()  # 只會是上面建立的子程序
        process.communicate()


def _hold(path: str, share: int, lock: bool) -> None:
    try:
        handle = win.open_shared(path, share)
        if lock:
            import msvcrt
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, fmt.FILE_BYTES)
        print("opened", flush=True)
    except OSError as exc:
        print(f"error {getattr(exc, 'winerror', None) or exc.errno}", flush=True)
    sys.stdin.read()


def _write(path: str) -> None:
    """一直改寫，直到被上一層結束；每次同步與讀回核對完成之後才回報版本。"""
    with Handle(Path(path)) as handle:
        journal = fmt.Journal(handle, GENERATION, STORE_ID, bytes(16))
        print("ready", flush=True)
        while True:
            journal.note(pending_for(journal.seq + 1), journal.seq + 1, 0)
            print(journal.seq, flush=True)


def kill_writer(path: Path, delay: float) -> int:
    """啟動寫入的子程序，等它開始之後在任意時間結束它；回傳它最後確認完成的版本。"""
    process = child("_write", str(path))
    lines: "queue.Queue[str]" = queue.Queue()
    reader = threading.Thread(target=lambda: [lines.put(line) for line in process.stdout], daemon=True)
    reader.start()
    try:
        if lines.get(timeout=30).strip() != "ready":
            raise OSError("子程序沒有開始寫入")
        time.sleep(delay)
    except queue.Empty:
        raise OSError("子程序沒有回應") from None
    finally:
        process.kill()  # 只會是上面建立的子程序
        process.wait()
        reader.join()
        process.stdin.close()
        process.stdout.close()
    done = [int(line) for line in iter_queue(lines) if line.endswith("\n")]
    return done[-1] if done else 0


def iter_queue(lines: "queue.Queue[str]"):
    while not lines.empty():
        yield lines.get()


def denied(path: Path, output: Path, kind: str) -> int:
    """由另一個一般帳號執行：確認讀不到受保護的檔案。"""
    marker = json.loads((Path(path.anchor) / MARKER_NAME).read_text(encoding="utf-8"))
    try:
        path.read_bytes()
        outcome = "readable"
    except PermissionError:
        outcome = "denied"
    except OSError as exc:
        outcome = code_of(exc)
    data = {"token": marker["token"], "kind": kind, "result": outcome, "same_account_rights": bool(WINDOWS and win.is_admin())}
    output.write_text(json.dumps(data), encoding="utf-8")
    return 0 if outcome == "denied" else 1


# ── 準備與清理 ──

def prepare(work: Path, mib: int) -> None:
    if not MIN_MIB <= mib <= MAX_MIB:
        raise Refused(f"虛擬磁碟的大小要在 {MIN_MIB} 到 {MAX_MIB} MB 之間")
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise Refused("--work 要是不存在或空的資料夾")
    if inside(work, BACKEND.parent):
        raise Refused("--work 不能在程式的資料夾裡")
    if not str(work).isascii() or '"' in str(work):
        raise Refused("--work 的路徑只能使用英文、數字與一般符號")
    work.mkdir(parents=True, exist_ok=True)
    require_room(work, mib * MIB)
    letter, vhdx = win.free_letter(), work / VHDX_NAME
    state = {"tool": "photobooth-ntfs-check", "token": secrets.token_hex(16), "letter": letter, "mib": mib}
    (work / STATE_NAME).write_text(json.dumps(state), encoding="utf-8")  # 先留下紀錄：之後任何一步中斷都能清理
    try:
        win.diskpart(create_script(vhdx, mib, letter), work / "diskpart.txt")
        Path(f"{letter}:\\{MARKER_NAME}").write_text(json.dumps({"token": state["token"]}), encoding="utf-8")
        Target(work)
    except BaseException:
        print("準備沒有完成，正在清理……", file=sys.stderr)
        with contextlib.suppress(OSError, Refused):
            cleanup(work)
        raise
    print(f"已建立 {mib} MB 的測試磁碟 {letter}:。測試後請執行 cleanup。")


def create_script(vhdx: Path, mib: int, letter: str) -> List[str]:
    """固定大小：建立時就佔滿空間，寫滿測試磁碟不會再用到宿主機的空間。只會選取剛建立的虛擬磁碟。"""
    return [f'create vdisk file="{vhdx}" maximum={mib} type=fixed', f'select vdisk file="{vhdx}"', "attach vdisk", "convert mbr",
            "create partition primary", f"format fs=ntfs label={LABEL} quick", f"assign letter={letter}"]


def cleanup(work: Path) -> None:
    """卸載並刪除工具自己建立的虛擬磁碟；可以重複執行。只依固定的檔名，不使用紀錄裡的路徑。"""
    read_state(work)
    vhdx = work / VHDX_NAME
    if vhdx.exists():
        with contextlib.suppress(OSError):  # 沒有掛載時 detach 會失敗；下面刪不掉才是真的有問題
            win.diskpart([f'select vdisk file="{vhdx}"', "detach vdisk"], work / "diskpart.txt")
        for attempt in range(10):
            try:
                vhdx.unlink()
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(1)
    (work / "diskpart.txt").unlink(missing_ok=True)
    (work / STATE_NAME).unlink()
    with contextlib.suppress(OSError):
        work.rmdir()  # 還有其他檔案時留著
    print("已卸載並刪除測試磁碟。")


# ── 報告 ──

class Report:
    """每一行立刻寫入 JSONL：中途中斷也留下已經完成的結果。"""

    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.folder, self.lines = folder, []  # type: Path, List[Dict[str, Any]]
        self.raw = open(folder / "ntfs-check.jsonl", "x", encoding="utf-8", newline="\n")

    def add(self, line: Dict[str, Any]) -> None:
        self.lines.append(line)
        self.raw.write(json.dumps(line, ensure_ascii=False) + "\n")
        self.raw.flush()
        os.fsync(self.raw.fileno())
        if line["type"] == "result":
            print(f"{line['item']} {line['check']}：{line['status']}{'。' + line['detail'] if line['detail'] else ''}", flush=True)

    def finish(self, environment: Dict[str, Any], stopped: Optional[str]) -> int:
        results = [line for line in self.lines if line["type"] == "result"]
        counts = Counter(line["status"] for line in results)
        real = environment["evidence"] == REAL and any(line["status"] != NOT_RUN for line in results)
        kinds = dict.fromkeys(EVIDENCE, NOT_RUN)
        kinds["格式原型測試"] = "另外執行，見 format_checks.py"
        if real:
            kinds["Windows NTFS 實測"] = "部分執行" if counts[NOT_RUN] else "已執行"
        elif environment["evidence"] == SIMULATED and environment["system"] == "Linux":
            kinds["Linux 模擬"] = "部分執行"
        summary = {"environment": environment, "counts": {name: counts[name] for name in (PASS, FAIL, NOT_RUN)}, "stopped": stopped,
                   "evidence": kinds, "results": results, "not_verified": ASSUMPTIONS}
        self.raw.close()
        (self.folder / "ntfs-check.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"通過 {counts[PASS]}、失敗 {counts[FAIL]}、尚未執行 {counts[NOT_RUN]}")
        return 2 if stopped else 1 if counts[FAIL] else 0


def environment_of(evidence: str, target: Optional[Target], note: str) -> Dict[str, Any]:
    """不包含電腦名稱、帳號、序號與路徑。"""
    found: Dict[str, Any] = {
        "type": "environment", "evidence": evidence, "host": note, "system": platform.system(), "release": platform.release(),
        "version": platform.version(), "machine": platform.machine(), "python": platform.python_version(), "format_version": fmt.VERSION,
        "power_loss": "沒有測試；N7 在 PR V-B"}
    if target:
        found |= {"edition": platform.win32_edition(), "file_system": target.volume["file_system"], "cluster": target.volume["cluster"],
                  "sector": target.volume["sector"], "volume_bytes": target.volume["total"], "disk": target.volume["disk"],
                  "bitlocker": win.bitlocker(target.letter), "defender": win.defender()}
    return found


def run_items(checks: Checks, items: List[str], report: Report) -> Optional[str]:
    """回傳提早停止的原因。沒有輪到的項目明確記為尚未執行。"""
    for index, item in enumerate(items):
        try:
            if checks.target:
                checks.target.check()
            for line in getattr(checks, item.lower())():
                report.add(line)
        except (Refused, KeyboardInterrupt) as exc:
            reason = str(exc) or "由使用者中止"
            for left in items[index:]:
                report.add(result(left, ITEMS[left], NOT_RUN, checks.evidence, "提早停止"))
            return reason
        except (OSError, subprocess.SubprocessError) as exc:
            detail = code_of(exc) if isinstance(exc, OSError) else type(exc).__name__
            report.add(result(item, ITEMS[item], FAIL, checks.evidence, f"執行途中發生錯誤：{detail}"))
            print(f"{item}：{exc}", file=sys.stderr)  # 可能有路徑，只顯示在畫面上，不寫進報告
    return None


def run(args: argparse.Namespace, evidence: str, target: Optional[Target], folder: Path) -> int:
    items = args.only or list(ITEMS)
    environment = environment_of(evidence, target, args.host_kind)
    report = Report(args.report)
    report.add(environment)
    stopped = None
    try:
        stopped = run_items(Checks(folder, evidence, args, target), items, report)
    finally:
        for item in ITEMS:
            if item not in items:
                report.add(result(item, ITEMS[item], NOT_RUN, evidence, "這次沒有選擇"))
        report.add(result("N7", "實體斷電", NOT_RUN, evidence, "不在這個工具裡，見 PR V-B"))
        code = report.finish(environment, stopped)
    if stopped:
        print(f"已經停止：{stopped}", file=sys.stderr)
    return code


PLAN = f"""這個指令只顯示說明，沒有寫入任何檔案。

1. prepare：在你指定的空資料夾建立固定大小的測試 VHDX（預設 {DEFAULT_MIB} MB），宿主機至少保留 {HOST_RESERVE // 1024 // MIB} GB。
2. run：核對目標確實是那個 VHDX，再執行 N1 到 N6 與 N8。N2 與 N5 會寫滿它，不會寫滿其他磁碟。
3. cleanup：卸載並刪除 VHDX。中途中斷、當機或重新開機之後也執行它。

只能用在專用、可以拋棄的 Windows 測試環境，不能用在正式主機。不會改變防毒、BitLocker 或服務設定。
實體斷電（N7）不在這個工具裡。完整步驟見 docs/ntfs-check.md。"""


def _items(text: str) -> List[str]:
    chosen = [item.strip().upper() for item in text.split(",") if item.strip()]
    if not chosen or not set(chosen) <= set(ITEMS):
        raise argparse.ArgumentTypeError("可以選擇 " + "、".join(ITEMS))
    return [item for item in ITEMS if item in chosen]


def _count(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("要大於 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Windows NTFS 前提驗證（只用在專用的測試環境）")
    commands = parser.add_subparsers(dest="command")
    for name in ("prepare", "run", "cleanup"):
        command = commands.add_parser(name)
        command.add_argument("--work", type=Path, required=True, help="工具專用的資料夾，VHDX 也在裡面")
        command.add_argument("--disposable-test-machine", action="store_true", help="確定這是專用、可以拋棄的測試環境")
        if name == "prepare":
            command.add_argument("--mib", type=int, default=DEFAULT_MIB, help="測試磁碟的大小（MB）")
    simulate = commands.add_parser("simulate", help="試跑，不是 Windows 實測")
    for command in (commands.choices["run"], simulate):
        command.add_argument("--report", type=Path, required=True, help="結果的資料夾；已經有結果時拒絕")
        command.add_argument("--only", type=_items, help="例如 N1,N2")
        command.add_argument("--samples", type=_count, default=200, help="N2 與 N5 每一種寫入的次數")
        command.add_argument("--kills", type=_count, default=1000, help="N6 在寫入開始之後結束子程序的次數")
        command.add_argument("--timings", type=_count, default=1000, help="N8 每一種大小的次數")
        command.add_argument("--host-kind", default="未說明", help="環境種類，例如 Hyper-V 虛擬機；不要填電腦名稱")
        command.add_argument("--denied-report", type=Path, help="另一個帳號執行 denied 的結果")
    other = commands.add_parser("denied", help="由另一個一般帳號執行，確認讀不到受保護的檔案")
    other.add_argument("--path", type=Path, required=True)
    other.add_argument("--json", type=Path, required=True)
    other.add_argument("--account-kind", default="未說明", help="例如 LOCAL SERVICE；不要填真實帳號名稱")
    hold = commands.add_parser("_hold")
    hold.add_argument("path")
    hold.add_argument("share", type=int)
    hold.add_argument("--lock", action="store_true")
    commands.add_parser("_write").add_argument("path")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        if args.command is None:
            print(PLAN)
        elif args.command == "_hold":
            _hold(args.path, args.share, args.lock)
        elif args.command == "_write":
            _write(args.path)
        elif args.command == "denied":
            return denied(args.path, args.json, args.account_kind)
        elif args.command == "simulate":
            with tempfile.TemporaryDirectory(prefix="ntfs-check-") as folder:
                return run(args, SIMULATED, None, Path(folder))
        else:
            require_windows_admin(args.disposable_test_machine)
            work = args.work.resolve()
            if args.command == "prepare":
                prepare(work, args.mib)
            elif args.command == "cleanup":
                cleanup(work)
            else:
                target = Target(work)
                if str(args.report.resolve())[0].upper() == target.letter:
                    raise Refused("結果不能放在測試磁碟裡")
                try:
                    return run(args, REAL, target, target.folder)
                finally:
                    shutil.rmtree(target.folder, ignore_errors=True)
        return 0
    except (Refused, OSError, ValueError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
