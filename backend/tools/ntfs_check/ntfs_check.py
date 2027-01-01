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
BATCH_NAME = "ntfs-check-batch.json"
DEFAULT_MIB, MIN_MIB, MAX_MIB = 1024, 64, 4096
HOST_RESERVE = 5 * 1024 * MIB  # 宿主機磁碟在整個過程中至少保留這麼多

PASS, DONE, SHORT, UNSURE, FAIL, NOT_RUN = "正式驗證通過", "執行成功", "樣本不足", "無法判定", "未通過", "尚未執行"
STATUSES = (PASS, DONE, SHORT, UNSURE, FAIL, NOT_RUN)  # DONE：結果正確而且樣本足夠，但環境不是 Windows 實測，不能當成驗收
GOOD, BAD, UNPROVED = "good", "bad", "unproved"       # 單一條件的判斷；狀態由 conclude() 決定
MINIMUM = {"normal": 10, "N2": 200, "N3": 20, "N4": 20, "N5": 200, "N6": 1000, "N8": 1000}  # 正式驗證每一種寫入方式的最低樣本數；操作手冊有說明
QUICK = {"samples": 5, "kills": 5, "timings": 10}       # --quick：只確認工具可以執行，一律不足以正式驗證
SIZES = (4096, 8192, 16384, 28672)                     # N8 核定的寫入大小
REPLACE_SIZES = (65536, 4096)                          # N2、N5 核定的替換大小
SPACE_ERRORS = {"ENOSPC", "Windows 錯誤 112", "Windows 錯誤 39"}
SHARING_VIOLATION = "error 32"
HELD_ERRORS = {"EACCES", "Windows 錯誤 32", "Windows 錯誤 33"}  # 占用與鎖定；EACCES 分不出權限問題，所以放開之後還要寫得進去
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
        start = (opened.written, opened.returned, opened.synced)
        journal.note(pending_for(journal.seq + 1), journal.seq + 1, 0)
        written, returned, synced = (now - then for now, then in zip((opened.written, opened.returned, opened.synced), start))
        if not written or written % fmt.BLOCK or returned != written or synced != 1:
            raise fmt.ShortError("寫入、同步或讀回沒有完整完成")  # 不算有效樣本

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


# ── 判定：只看收集到的證據，不碰檔案，所以每一種情況都能單獨測試 ──

Finding = Tuple[str, str]  # (GOOD、BAD 或 UNPROVED, 原因)
Samples = Dict[str, Tuple[int, int]]  # 名稱 → (有效樣本數, 最低樣本數)


def conclude(finding: Finding, samples: Samples, evidence: str) -> Tuple[str, str]:
    """狀態與說明。順序：未通過、無法判定、樣本不足，最後才是通過；不是 Windows 實測時最多只到執行成功。"""
    state, detail = finding
    if state != GOOD:
        return (FAIL if state == BAD else UNSURE), detail
    missing = [f"{name} {count}／{least}" for name, (count, least) in samples.items() if count < least]
    if missing:
        return SHORT, "樣本不足：" + "、".join(missing)
    return (PASS if evidence == REAL else DONE), detail


def judge_full(before: Tries, replaced: List[Tries], after: Tries, later: Tries, free: Tuple[int, int]) -> Finding:
    """測試期間磁碟是不是真的一直是滿的，而且替換失敗的原因就是空間不足。"""
    for name, tries in (("寫滿之前", before), ("清出空間之後", later)):
        if tries.errors or not tries.done:
            return UNPROVED, f"{name}，正常替換沒有全部成功，不能證明失敗是空間不足造成的"
    if max(free) >= min(REPLACE_SIZES):
        return UNPROVED, f"測試期間還有 {max(free)} 位元組可用，沒有達到空間不足"
    for tries in (*replaced, after):
        if tries.done or not tries.errors:
            return UNPROVED, f"{tries.method}：仍有成功或沒有執行，不能證明磁碟已滿"
        if other := set(tries.errors) - SPACE_ERRORS:
            return UNPROVED, f"{tries.method}：失敗原因不是空間不足（{'、'.join(sorted(other))}）"
    return GOOD, ""


def judge_rewrites(tries: List[Tries], good: bool) -> Finding:
    if broken := [item for item in tries if item.errors]:
        return BAD, "；".join(f"{item.method}：失敗 {sum(item.errors.values())} 次" for item in broken)
    return (GOOD, "") if good else (BAD, "最後讀回的內容不正確")


def worst(*findings: Finding) -> Finding:
    return next((item for state in (BAD, UNPROVED) for item in findings if item[0] == state), (GOOD, ""))


def judge_holder(expected: str, held: "Held", tries: Tries, good: bool) -> Finding:
    """占用程式的實際結果要和這一項宣稱的相同，才能拿寫入結果當證據。"""
    if held.state != expected:
        return UNPROVED, f"占用程式的結果是 {held.state}，不是 {expected}"
    if expected == "opened" and not held.alive:
        return UNPROVED, "占用程式在寫入期間就結束了"
    return judge_rewrites([tries], good)


def judge_refused(held: "Held", tries: Tries, released: Tries, good: bool) -> Finding:
    """占用程式先占住：寫入應該被拒絕，而且檔案維持完整。"""
    if not good:
        return BAD, "寫入被拒絕之後，檔案內容不完整"
    if held.state != "opened" or not held.alive:
        return UNPROVED, f"占用程式沒有成功占住檔案（{held.state}）"
    if tries.done or not tries.errors:
        return UNPROVED, "占住期間仍有寫入成功，沒有出現要測試的情況"
    if other := set(tries.errors) - HELD_ERRORS:
        return UNPROVED, f"寫入失敗的原因不是占用（{'、'.join(sorted(other))}）"
    if released.errors or not released.done:
        return UNPROVED, "占用程式結束之後仍然寫不進去，不能證明失敗是占用造成的"
    return GOOD, ""


def judge_scan(exit_code: Optional[int], during: Tries, good: bool) -> Finding:
    """during 只包含掃描程序還在執行時完成的寫入。"""
    if during.errors or not good:
        return judge_rewrites([during], good)
    if exit_code is None:
        return UNPROVED, "掃描沒有在時限內結束"
    if exit_code:
        return UNPROVED, f"掃描程序的結束代碼是 {exit_code}，不能證明掃描完成"
    if not during.done:
        return UNPROVED, "掃描期間沒有完成任何寫入"
    return GOOD, ""


def judge_shadow(kept: List[Optional[bool]]) -> Finding:
    """每一段測試之後陰影複製都還在，才算在有陰影複製的情況下測試。"""
    if not kept or None in kept:
        return UNPROVED, "無法確認陰影複製是否還在"
    return (GOOD, "") if all(kept) else (UNPROVED, "Windows 在測試期間已經自行刪除陰影複製")


LOCAL_SERVICE, ORDINARY, ADMINISTRATOR, SERVICE, OTHER_ROLE = "LOCAL SERVICE", "一般 Windows 使用者", "系統管理員", "服務帳號", "其他"
ROLES_DENIED = (LOCAL_SERVICE, ORDINARY)  # 必須讀不到受保護檔案的帳號種類，各自判定
EVIDENCE_HOURS = 24


def role_of(user: str, groups: List[str]) -> str:
    """由 SID 判斷帳號種類。系統管理員群組即使目前沒有提升權限也算。"""
    if user == "S-1-5-19":
        return LOCAL_SERVICE
    if "S-1-5-32-544" in groups or user == "S-1-5-18":
        return ADMINISTRATOR
    if user == "S-1-5-20" or user.startswith("S-1-5-80-") or "S-1-5-6" in groups:
        return SERVICE
    return ORDINARY if user.startswith(("S-1-5-21-", "S-1-12-1-")) else OTHER_ROLE


def judge_denied(role: str, reports: List[Dict[str, Any]], batch: Optional[Dict[str, Any]], now: Dict[str, Any], clock: float) -> Optional[Finding]:
    """另一個帳號的拒絕結果是不是同一批次、同一個磁碟、同一個檔案實例與同一份權限。沒有這種帳號的結果時是 None。"""
    mine = [report for report in reports if report.get("role") == role]
    if not mine:
        return None
    for report in mine:
        if batch is None or report.get("token") != batch["token"] or report.get("batch") != batch["batch"]:
            return UNPROVED, "結果不屬於這個測試磁碟的這一個批次"
        if not now or now != batch["instance"]:
            return UNPROVED, "受測檔案或權限在建立批次之後已經改變"
        started, finished = report.get("started_at"), report.get("finished_at")
        if not isinstance(started, (int, float)) or not isinstance(finished, (int, float)) \
                or not batch["created_at"] <= started <= finished <= clock or clock - batch["created_at"] > EVIDENCE_HOURS * 3600:
            return UNPROVED, "結果的時間不在這個批次的有效期間"
        if report.get("result") == "readable":
            return BAD, "這個帳號讀得到受保護的檔案"
        if report.get("result") != "denied":
            return UNPROVED, f"結果是 {report.get('result')}，不是權限拒絕"
    return GOOD, ""


# ── 各項目 ──

class Checks:
    """evidence 說明結果屬於哪一種證據。target 是 None 時是模擬：不寫滿磁碟，也沒有 Windows 專屬項目。"""

    def __init__(self, folder: Path, evidence: str, args: argparse.Namespace, target: Optional[Target] = None) -> None:
        self.folder, self.evidence, self.args, self.target = folder, evidence, args, target
        self.path = folder / "emergency.bin"

    def _result(self, item: str, name: str, finding: Optional[Finding], detail: str = "", samples: Optional[Samples] = None, **data: Any) -> Dict[str, Any]:
        """finding 是 None 時是尚未執行，detail 說明原因。"""
        if finding is None:
            return result(item, name, NOT_RUN, self.evidence, detail, **data)
        status, reason = conclude(finding, samples or {}, self.evidence)
        counted = {"samples": {key: {"有效": count, "最低": least} for key, (count, least) in samples.items()}} if samples else {}
        return result(item, name, status, self.evidence, reason or detail, **counted, **data)

    def _fresh(self) -> None:
        self.path.unlink(missing_ok=True)
        create(self.path)

    def n1(self) -> List[Dict[str, Any]]:
        self._fresh()
        if not self.target:
            return [self._result("N1", "實際配置的空間", None, "只有 Windows NTFS 有壓縮、加密與稀疏屬性可以核對")]
        flags, size = win.attributes(self.path), win.allocated(self.path)
        special = flags & (win.COMPRESSED | win.SPARSE | win.ENCRYPTED | win.REPARSE)
        whole = (GOOD, "") if size >= fmt.FILE_BYTES and not special else (BAD, "沒有完整配置空間，或有壓縮、稀疏、加密屬性")
        found = [self._result("N1", "實際配置的空間", whole, allocated=size, size=self.path.stat().st_size, special_attributes=special)]
        packed = self.folder / "compressed.bin"  # 對照組：壓縮的檔案一定要看得出來
        packed.write_bytes(bytes(fmt.FILE_BYTES))
        done = subprocess.run(["compact", "/c", str(packed)], capture_output=True)
        seen = bool(win.attributes(packed) & win.COMPRESSED) and win.allocated(packed) < fmt.FILE_BYTES
        found.append(self._result("N1", "看得出被壓縮的檔案", None if done.returncode else (GOOD, "") if seen else (BAD, "看不出被壓縮的檔案"),
                                  "無法在測試磁碟建立壓縮檔案" if done.returncode else "", allocated=win.allocated(packed)))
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

    def _when_full(self) -> Tuple[Finding, Finding, Samples, Samples, Dict[str, Any]]:
        """核定矩陣：寫滿前後的正常替換、兩種大小的替換、兩種就地改寫。回傳（磁碟已滿的證據, 就地改寫的結果, 各自的樣本數, 資料）。"""
        self._fresh()
        normal, times, least = self.folder / "normal.json", self.args.samples, MINIMUM["N2"]
        before = replacing(normal, MINIMUM["normal"], REPLACE_SIZES[0])
        with Handle(self.path) as handle, self._full() as space:
            start = shutil.disk_usage(self.folder).free
            replaced = [replacing(normal, times, size) for size in REPLACE_SIZES]
            kept = rewrite(self.path, times, handle=handle)
            opened = rewrite(self.path, times, reopen=True)
            good = intact(self.path)
            after = replacing(normal, MINIMUM["normal"], min(REPLACE_SIZES))  # 改寫之後仍然是滿的
            end = shutil.disk_usage(self.folder).free
        later = replacing(normal, MINIMUM["normal"], REPLACE_SIZES[0])
        full = judge_full(before, replaced, after, later, (start, end))
        tried = {item.method: (sum(item.errors.values()), least) for item in replaced}
        tried |= {"寫滿之前的正常替換": (before.done, MINIMUM["normal"]), "清出空間之後的正常替換": (later.done, MINIMUM["normal"])}
        done = {item.method: (item.done, least) for item in (kept, opened)}
        return full, judge_rewrites([kept, opened], good), tried, done, {
            "space": space | {"開始時可用": start, "結束時可用": end}, "readback": good,
            "tries": [item.report() for item in (before, *replaced, kept, opened, after, later)]}

    def n2(self) -> List[Dict[str, Any]]:
        names = ("磁碟真的已滿，而且替換檔案會失敗", "磁碟已滿時就地改寫")
        if not self.target:
            return [self._result("N2", name, None, "模擬不會寫滿任何磁碟") for name in names]
        full, rewritten, tried, done, data = self._when_full()
        return [self._result("N2", names[0], full, samples=tried, **data),
                self._result("N2", names[1], worst(rewritten, full), samples=tried | done)]

    def n3(self) -> List[Dict[str, Any]]:
        names = ("其他程式已經開啟檔案時就地改寫", "應急紀錄開啟時，Windows 拒絕會阻擋寫入的開啟方式", "其他程式先占住檔案，寫入被拒絕時內容完整", "防毒掃描")
        if not self.target:
            return [self._result("N3", name, None, "只有 Windows 有檔案共用模式") for name in names]
        rows: List[Dict[str, Any]] = []
        found: Dict[str, List[Finding]] = {name: [] for name in names}
        counts: Dict[str, List[int]] = {name: [] for name in names}

        def add(name: str, mode: str, order: str, held: Held, tries: List[Tries], finding: Finding, count: int) -> None:
            found[name].append(finding)
            counts[name].append(count)
            rows.extend({"占用方式": mode, "順序": order, "占用程式": held.state, "寫入結束時仍在占用": held.alive, **item.report()} for item in tries)

        times = MINIMUM["N3"]
        for mode, share in (("讀取、寫入、刪除都共用", 7), ("讀取與寫入共用", 3), ("只共用讀取", 1), ("完全不共用", 0)):
            self._fresh()
            with Handle(self.path) as handle, holding(self.path, share) as held:
                tries = rewrite(self.path, times, handle=handle)
                held.check()
            expect = "opened" if share & 2 else SHARING_VIOLATION
            add(names[0] if share & 2 else names[1], mode, "應急紀錄先開啟", held, [tries], judge_holder(expect, held, tries, intact(self.path)), tries.done)
            with holding(self.path, share) as held:
                opened = rewrite(self.path, times, reopen=True)
                replaced = replacing(self.folder / "unused.json", 0, fmt.FILE_BYTES)
                replaced.attempt(lambda: replace_file(self.path, self.path.read_bytes()))
                held.check()
            good = intact(self.path)
            if share & 2:
                add(names[0], mode, "占用程式先開啟", held, [opened, replaced], judge_holder("opened", held, opened, good), opened.done)
            else:
                add(names[2], mode, "占用程式先開啟", held, [opened, replaced], judge_refused(held, opened, rewrite(self.path, 2, reopen=True), good), sum(opened.errors.values()))
        self._fresh()
        with Handle(self.path) as handle, holding(self.path, 7, lock=True) as held:
            locked = rewrite(self.path, times, handle=handle)
            held.check()
        good = intact(self.path)
        add(names[2], "鎖住檔案內容", "應急紀錄先開啟", held, [locked], judge_refused(held, locked, rewrite(self.path, 2, reopen=True), good), sum(locked.errors.values()))
        results = [self._result("N3", name, worst(*found[name]), samples={"每種占用方式": (min(counts[name]), times)}) for name in names[:3]]
        results[0]["tries"] = rows
        return [*results, self._scan()]

    def _scan(self) -> Dict[str, Any]:
        status, program = win.defender(), win.scanner()
        if not status.get("real_time") or program is None:
            return self._result("N3", "防毒掃描", None, "這個環境沒有開啟 Defender 即時保護；工具不會改變防毒設定", defender=status)
        self._fresh()
        try:
            scan = subprocess.Popen([str(program), "-Scan", "-ScanType", "3", "-File", str(self.path), "-DisableRemediation"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return self._result("N3", "防毒掃描", None, f"掃描程序沒有啟動（{code_of(exc)}）", defender=status)
        try:
            with Handle(self.path) as handle:
                during = writes_while(scan, lambda: rewrite(self.path, 1, handle=handle))
            try:
                code: Optional[int] = scan.wait(timeout=SCAN_SECONDS)
            except subprocess.TimeoutExpired:
                code = None
        finally:
            if scan.poll() is None:
                scan.kill()  # 只會是上面啟動的掃描指令；防毒服務不受影響
                scan.wait()
        return self._result("N3", "防毒掃描", judge_scan(code, during, intact(self.path)), samples={"掃描期間的寫入": (during.done, MINIMUM["N3"])},
                            defender=status, scan_exit=code, tries=[during.report()])

    def n4(self) -> List[Dict[str, Any]]:
        names = {role: f"{role} 不能讀取" for role in ROLES_DENIED}
        own, service = "系統管理員（目前帳號）可以使用，資料夾權限正確", "實際受限服務帳號"
        if not self.target:
            return [self._result("N4", name, None, "只有 Windows 有這些權限") for name in (own, *names.values(), service)]
        batch = Batch(self.target)
        reports = [json.loads(path.read_text(encoding="utf-8-sig")) for path in self.args.denied_report]
        if not reports:
            batch.create()  # 帶入其他帳號的結果時，絕不重新建立受測檔案
        found = []
        if batch.record is None:
            found.append(self._result("N4", own, (UNPROVED, "沒有這個測試磁碟的權限批次；請先不帶 --denied-report 執行一次 N4")))
        else:
            tries = rewrite(batch.path, MINIMUM["N4"])
            problems = batch.problems()
            finding = (BAD, "；".join(problems)) if problems else judge_rewrites([tries], intact(batch.path))
            if not win.is_admin():
                finding = worst(finding, (UNPROVED, "目前帳號不是系統管理員"))
            found.append(self._result("N4", own, finding, samples={"就地改寫": (tries.done, MINIMUM["N4"])}, tries=[tries.report()]))
        now = batch.instance()
        for role, name in names.items():
            finding = judge_denied(role, reports, batch.record, now, time.time())
            count = sum(report.get("role") == role for report in reports)
            found.append(self._result("N4", name, finding, "沒有這種帳號的結果，見操作手冊" if finding is None else "", batch=(batch.record or {}).get("batch"), reports=count))
        found.append(self._result("N4", service, None, "服務帳號要能使用自己的資料夾，只能在 Windows 正式服務環境驗證"))
        return found

    def n5(self) -> List[Dict[str, Any]]:
        if not self.target:
            return [self._result("N5", name, None, "只有 Windows 有這項功能") for name in ("陰影複製", "BitLocker")]
        return [self._shadow(), self._bitlocker()]

    def _shadow(self) -> Dict[str, Any]:
        assert self.target
        self._fresh()
        try:
            shadow = win.create_shadow(self.target.letter)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return self._result("N5", "陰影複製", None, f"無法在測試磁碟建立陰影複製（{type(exc).__name__}）")
        kept: List[Optional[bool]] = []

        def look() -> None:
            try:
                kept.append(win.shadow_exists(shadow))
            except (OSError, ValueError, subprocess.TimeoutExpired):
                kept.append(None)

        try:
            look()
            with Handle(self.path) as handle:
                first = rewrite(self.path, self.args.samples, handle=handle)
            look()
            full, rewritten, tried, done, data = self._when_full()
            look()
        finally:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                win.delete_shadow(shadow)
        samples = tried | done | {"還有空間時就地改寫": (first.done, MINIMUM["N5"])}
        return self._result("N5", "陰影複製", worst(rewritten, judge_rewrites([first], True), full, judge_shadow(kept)), samples=samples,
                            shadow_kept={"建立之後": kept[0], "改寫之後": kept[1], "寫滿並改寫之後": kept[2]}, **data)

    def _bitlocker(self) -> Dict[str, Any]:
        assert self.target
        status = win.bitlocker(self.target.letter)
        if status != "On":
            return self._result("N5", "BitLocker", None, "測試磁碟沒有啟用 BitLocker；工具不會自己啟用，見操作手冊", bitlocker=status)
        full, rewritten, tried, done, data = self._when_full()
        still = win.bitlocker(self.target.letter)
        on: Finding = (GOOD, "") if still == "On" else (UNPROVED, "測試結束時 BitLocker 已經不是啟用狀態")
        return self._result("N5", "BitLocker", worst(rewritten, full, on), samples=tried | done, bitlocker=still, **data)

    def n6(self) -> List[Dict[str, Any]]:
        self._fresh()
        rng, seen, acknowledged = random.Random(6), Counter(), 2
        for number in range(self.args.kills):
            if self.target and number % 100 == 0:
                self.target.quick_check()
            acknowledged = max(acknowledged, kill_writer(self.path, rng.uniform(0, 0.03)))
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
        bad = seen["遺失已經確認的寫入"] + seen["採用了不正確的內容"]
        finding = (BAD, f"{bad} 次遺失已經確認的寫入，或採用了不正確的內容") if bad else (GOOD, "")
        return [self._result("N6", "寫入中結束程序", finding, samples={"有效中斷": (sum(seen.values()), MINIMUM["N6"])}, outcomes=dict(seen))]

    def n8(self) -> List[Dict[str, Any]]:
        self._fresh()
        rows, normal = [], self.folder / "normal.bin"
        with Handle(self.path) as handle:
            for size in SIZES:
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
                    started = time.perf_counter()
                    replace_file(normal, data)
                    took["建立新檔案再替換"].append(time.perf_counter() - started)
                rows += [{"方式": name, "位元組": size, **percentiles(values)} for name, values in took.items()]
        samples = {f"{row['方式']}（{row['位元組']} 位元組）": (row["樣本數"], MINIMUM["N8"]) for row in rows}
        return [self._result("N8", "寫入與同步的時間", (GOOD, ""), "只記錄時間，沒有設定門檻；通過只代表每一次寫入與讀回都成功", samples, timings_ms=rows)]


def percentiles(seconds: List[float]) -> Dict[str, Any]:
    values = sorted(value * 1000 for value in seconds)
    at = {name: round(values[max(0, -(-len(values) * part // 100) - 1)], 3) for name, part in (("P50", 50), ("P95", 95), ("P99", 99))}
    return {"樣本數": len(values), **at, "最大值": round(values[-1], 3)}


# ── 工具自己的子程序 ──

def child(*arguments: str) -> "subprocess.Popen[str]":
    return subprocess.Popen([sys.executable, str(HERE / "ntfs_check.py"), *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="ascii")


class Held:
    """占用程式有沒有開啟成功，以及寫入結束時是不是還占著。"""

    def __init__(self, state: str, process: Any = None) -> None:
        self.state, self.process, self.alive = state, process, False

    def check(self) -> None:
        self.alive = self.state == "opened" and self.process.poll() is None


@contextlib.contextmanager
def holding(path: Path, share: int, lock: bool = False):
    """另一個程式以指定方式開啟檔案，直到離開這個區塊。"""
    process = child("_hold", str(path), str(share), *(["--lock"] if lock else []))
    try:
        yield Held(process.stdout.readline().strip(), process)
    finally:
        process.kill()  # 只會是上面建立的子程序
        process.communicate()


SCAN_SECONDS = 120


def writes_while(process: Any, write: Callable[[], Tries]) -> Tries:
    """process 執行期間的寫入。寫完時它已經結束的那一次不算。"""
    total, stop = Tries("就地改寫（掃描期間）"), time.monotonic() + SCAN_SECONDS
    while process.poll() is None and time.monotonic() < stop:
        part = write()
        if process.poll() is None or part.errors:
            total.done, total.errors = total.done + part.done, total.errors + part.errors
            total.written, total.returned, total.synced = total.written + part.written, total.returned + part.returned, total.synced + part.synced
    return total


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
    """啟動寫入的子程序，確認第一次寫入完成之後，在任意時間結束它；回傳它最後確認完成的版本。

    先等第一次完成，每一次結束才都落在持續寫入的期間，和電腦的速度無關。"""
    process = child("_write", str(path))
    lines: "queue.Queue[str]" = queue.Queue()
    reader = threading.Thread(target=lambda: [lines.put(line) for line in process.stdout], daemon=True)
    reader.start()
    try:
        if lines.get(timeout=30).strip() != "ready":
            raise OSError("子程序沒有開始寫入")
        first = lines.get(timeout=30)
        time.sleep(delay)
        if process.poll() is not None:
            raise OSError("子程序自己結束了，不是被中斷")
    except queue.Empty:
        raise OSError("子程序沒有回應") from None
    finally:
        process.kill()  # 只會是上面建立的子程序
        process.wait()
        reader.join()
        process.stdin.close()
        process.stdout.close()
    done = [int(line) for line in (first, *iter_queue(lines)) if line.endswith("\n")]
    return done[-1]


def iter_queue(lines: "queue.Queue[str]"):
    while not lines.empty():
        yield lines.get()


class Batch:
    """N4 的受測檔案實例。其他帳號的結果只對建立時的那一個檔案與那一份權限有效。"""

    def __init__(self, target: Target) -> None:
        sys.path.insert(0, str(BACKEND))
        from app import windows_acl  # 和產品相同的權限與檢查；只使用，不修改
        self.acl, self.target = windows_acl, target
        self.folder = target.root / "private"
        self.path = self.folder / "emergency.bin"
        self.file = target.work / BATCH_NAME  # 放在只有系統管理員使用的工作資料夾，不在測試磁碟
        self.record: Optional[Dict[str, Any]] = None
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            record = json.loads(self.file.read_text(encoding="utf-8"))
            if record["token"] == target.state["token"] and {"batch", "created_at", "instance"} <= record.keys():
                self.record = record

    def instance(self) -> Dict[str, Any]:
        """檔案編號與建立時間認得出重新建立，權限的雜湊認得出改過設定。序號只留在工作資料夾。"""
        try:
            info = os.stat(self.path)
            rights = win.rights(self.folder) + win.rights(self.path)
        except (OSError, subprocess.SubprocessError):
            return {}
        return {"serial": self.target.volume["serial"], "file": info.st_ino, "born": getattr(info, "st_birthtime_ns", None),
                "rights": hashlib.sha256(rights).hexdigest()}

    def problems(self) -> List[str]:
        return list(filter(None, (self.acl.problem(self.folder, directory=True), self.acl.problem(self.path, directory=False))))

    def create(self) -> None:
        if not self.folder.exists():
            self.acl.create_private_directory(self.folder)
        self.path.unlink(missing_ok=True)
        create(self.path)
        self.record = {"token": self.target.state["token"], "batch": secrets.token_hex(8), "created_at": time.time(), "instance": self.instance()}
        self.file.write_text(json.dumps(self.record), encoding="utf-8")
        (self.target.root / BATCH_NAME).write_text(json.dumps({"batch": self.record["batch"]}), encoding="utf-8")


def denied(path: Path, output: Path) -> int:
    """由另一個帳號執行：確認讀不到受保護的檔案。帳號種類由 Windows 判斷，不由執行的人填寫。"""
    if not WINDOWS:
        raise Refused("只能在 Windows 執行")
    started = time.time()
    root = Path(path.anchor)
    marker = json.loads((root / MARKER_NAME).read_text(encoding="utf-8"))  # 讀得到標記：磁碟本身可以使用，拒絕的是受保護的檔案
    batch = json.loads((root / BATCH_NAME).read_text(encoding="utf-8"))
    data = {"token": marker["token"], "batch": batch["batch"], "role": role_of(*win.account()), "result": win.read_outcome(str(path)),
            "started_at": started, "finished_at": time.time()}
    output.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return 0 if data["result"] == "denied" else 1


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
    (work / BATCH_NAME).unlink(missing_ok=True)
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
            kinds["Windows NTFS 實測"] = "已執行" if summary_complete(results) else "部分執行"
        elif environment["evidence"] == SIMULATED and environment["system"] == "Linux":
            kinds["Linux 模擬"] = "部分執行"
        summary = {"environment": environment, "counts": {name: counts[name] for name in STATUSES}, "stopped": stopped,
                   "qualified": not stopped and {line["item"] for line in results} >= ITEMS.keys()
                   and all(line["status"] == PASS for line in results if line["item"] in ITEMS),  # 只看這個工具的項目；N7 另外驗證
                   "minimum_samples": MINIMUM, "evidence": kinds, "results": results, "not_verified": ASSUMPTIONS}
        self.raw.close()
        (self.folder / "ntfs-check.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        print("、".join(f"{name} {counts[name]}" for name in STATUSES))
        print("這個工具的完整驗收資格：" + ("符合" if summary["qualified"] else "不符合"))
        return 2 if stopped else 1 if counts[FAIL] else 3 if counts[SHORT] or counts[UNSURE] else 0


def summary_complete(results: List[Dict[str, Any]]) -> bool:
    return all(line["status"] == PASS for line in results if line["item"] in ITEMS)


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


def fill_counts(args: argparse.Namespace) -> None:
    formal = {"samples": max(MINIMUM["N2"], MINIMUM["N5"]), "kills": MINIMUM["N6"], "timings": MINIMUM["N8"]}
    for name, count in (QUICK if args.quick else formal).items():
        if getattr(args, name) is None:
            setattr(args, name, count)


def run(args: argparse.Namespace, evidence: str, target: Optional[Target], folder: Path) -> int:
    fill_counts(args)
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
        command.add_argument("--quick", action="store_true", help="用很少的樣本確認工具可以執行；結果是樣本不足，不能當成驗收")
        command.add_argument("--samples", type=_count, help=f"N2 與 N5 每一種寫入的次數（正式驗證至少 {MINIMUM['N2']}）")
        command.add_argument("--kills", type=_count, help=f"N6 中斷的次數（正式驗證至少 {MINIMUM['N6']}）")
        command.add_argument("--timings", type=_count, help=f"N8 每一種大小與方式的次數（正式驗證至少 {MINIMUM['N8']}）")
        command.add_argument("--host-kind", default="未說明", help="環境種類，例如 Hyper-V 虛擬機；不要填電腦名稱")
        command.add_argument("--denied-report", type=Path, action="append", default=[], help="另一個帳號執行 denied 的結果；可以重複使用")
    other = commands.add_parser("denied", help="由另一個一般帳號執行，確認讀不到受保護的檔案")
    other.add_argument("--path", type=Path, required=True)
    other.add_argument("--json", type=Path, required=True)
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
            return denied(args.path, args.json)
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
