"""驗收工具共用的安全規則：測試資料的隔離與清理、磁碟預算、報告的允許欄位。只用標準函式庫。

- 會寫入的工具只在 Workspace 自己建立的子資料夾裡寫入，也只刪除它。標記檔只是其中一項依據：還要確認實際路徑、
  檔案識別資料，以及和正式資料夾沒有重疊；任何一項無法確認就停止。
- 報告只能含有明確列出的欄位（admit()），寫入前再掃描一次機密與識別資訊；找到時不產生報告。

在 backend 資料夾執行：
    python tools/acceptance.py clean --temp <測試資料夾>      列出並刪除中斷後留下的測試工作資料夾
    python tools/acceptance.py matrix                         列出全部驗收項目與判定規則
    python tools/acceptance.py mark-test-install --storage <測試安裝的 storage> --formal-storage <正式 storage>
"""

import argparse
import contextlib
import getpass
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shutil
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple, Union

VERSION = "1.1"  # 1.0 沒有主機與批次編號，只供歷史參考
TOOLS = Path(__file__).resolve().parent
BACKEND = TOOLS.parent
for _folder in (str(BACKEND / "benchmarks"), str(TOOLS), str(BACKEND)):  # 嵌入版 Python 不會自己加入執行中檔案的資料夾
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

import acceptance_files  # noqa: E402  要先加入上面的資料夾
from acceptance_files import Held  # noqa: E402

GB = 1024 ** 3
MARK = ".photobooth-acceptance.json"
WORK_PREFIX = "photobooth-"
MIN_RESERVE_GB = 2.0
MAX_RESERVE_GB = 20.0
# 有這些檔案的資料夾就是服務的資料夾：裡面（任何一層）都不能放測試資料
PRODUCT_FILES = ("accounts.json", "photo_codes.json", "pickup_access.json", "system_settings.json",
                 "pickup-guard.json", "pickup-ledger.json", "mfa-master-key.json")
# 結束代碼：0 完成而且沒有問題；2 參數錯誤（argparse）
FAILED, UNSAFE, CANNOT_DECIDE, NO_SPACE = 1, 3, 4, 5
SIMULATED, TEST_MACHINE, FORMAL_HOST, EXTERNAL = "simulated", "test-machine", "formal-host", "external-client"
ORIGINS = {
    SIMULATED: "模擬資料，不是正式主機的驗收結果",
    TEST_MACHINE: "隔離的測試機，不是正式主機的驗收結果",
    FORMAL_HOST: "在正式主機執行，照片是合成的；只代表這台主機",
    EXTERNAL: "在外部網路的另一台裝置執行，經由核准的測試通道量測正式主機的測試照片",
}


class AcceptanceError(RuntimeError):
    """驗收工具不能繼續；訊息說明原因。exit_code 是程式的結束代碼。"""
    exit_code = FAILED


class UnsafePathError(AcceptanceError):
    """路徑不安全，或無法確認是不是安全。"""
    exit_code = UNSAFE


class LowSpaceError(AcceptanceError):
    exit_code = NO_SPACE


class ReportError(AcceptanceError):
    """報告含有不允許的欄位或內容，沒有寫入。"""


# ── 環境變數 ────────────────────────────────────────────────

# 只留下作業系統需要的，以及決定資料夾位置的。服務的憑證不留在工具的程序裡，也不會傳給子程序
SYSTEM_VARIABLES = {
    "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "USERNAME",
    "USERDOMAIN", "USER", "LANG", "LC_ALL", "LOCALAPPDATA", "APPDATA", "VIRTUAL_ENV", "PYTHONUTF8", "PYTHONIOENCODING",
}
FOLDER_VARIABLES = {"PB_TEST_STORAGE_DIR", "MFA_SECRETS_DIR", "LOG_DIR", "BACKUP_WORK_DIR"}
_SENSITIVE_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|KEY|AUTH|CREDENTIAL|COOKIE", re.I)
_dropped: Set[str] = set()  # 移除的憑證內容：只用來確認沒有出現在報告


def drop_credentials() -> None:
    """工具一開始就呼叫：從這個程序的環境移除用不到的變數。"""
    for name in list(os.environ):
        if name.upper() not in SYSTEM_VARIABLES | FOLDER_VARIABLES:
            value = os.environ.pop(name)
            if _SENSITIVE_NAME.search(name) and len(value) >= 6:
                _dropped.add(value)


# ── 路徑 ────────────────────────────────────────────────────

def is_redirect(path: Path) -> bool:
    """符號連結、Windows 的目錄連接點、掛載點，以及雲端同步的替代檔。讀不到時拋出 OSError。"""
    return acceptance_files.redirects(os.lstat(path))


def _identity(path: Path) -> Tuple[int, int]:
    try:
        return acceptance_files.identity(os.stat(path))
    except acceptance_files.NotSameError as error:
        raise UnsafePathError("這個磁碟沒有檔案識別資料，無法確認資料夾是不是同一個") from error


def real_folder(path: Union[str, Path], what: str) -> Path:
    """已經存在的資料夾的實際路徑。途中任何一層是連結、目錄連接點或網路位置時停止：無法保證之後還指向同一個地方。"""
    folder = Path(os.path.abspath(path))
    if str(folder).startswith("\\\\"):
        raise UnsafePathError(f"{what}不能是網路位置或特殊路徑")
    try:
        for part in (*reversed(folder.parents), folder):
            if is_redirect(part):
                raise UnsafePathError(f"{what}的路徑經過連結或目錄連接點，無法確認實際位置")
        real = Path(os.path.realpath(folder, strict=True))
        if not real.is_dir():
            raise UnsafePathError(f"{what}不是資料夾")
        if str(real).startswith("\\\\") or _identity(real) != _identity(folder):
            raise UnsafePathError(f"無法確認{what}的實際位置")
        return real
    except OSError as error:
        raise UnsafePathError(f"無法確認{what}（{error.strerror or type(error).__name__}）") from error


def _inside(inner: Path, outer: Path) -> bool:
    inner, outer = Path(os.path.normcase(inner)), Path(os.path.normcase(outer))
    return inner == outer or outer in inner.parents


def overlaps(target: Path, other: Path) -> bool:
    """同一個資料夾，或其中一個在另一個裡面。另外比對檔案識別資料：同一個資料夾可能有兩種寫法（代用磁碟機、短檔名、掛載）。"""
    try:
        other = Path(os.path.realpath(other))
        if _inside(target, other) or _inside(other, target):
            return True
        if other.exists() and _identity(other) in {_identity(part) for part in (target, *target.parents)}:
            return True
        return _identity(target) in {_identity(part) for part in (other, *other.parents) if part.exists()}
    except OSError as error:
        raise UnsafePathError(f"無法確認測試資料夾和正式資料是否分開（{error.strerror or type(error).__name__}）") from error


def product_folders() -> Dict[str, Path]:
    """這份程式使用的資料夾。環境變數和服務不同時位置也不同，所以另外要用 --formal-storage 指定正式的 storage。"""
    try:
        from app import config
    except Exception as error:
        raise UnsafePathError(f"讀不到服務的資料夾設定，無法確認測試資料是否分開（{type(error).__name__}）") from error
    return {"storage": config.STORAGE_DIR, "受保護資料夾": config.MFA_SECRETS_DIR, "日誌": config.LOG_DIR,
            "備份工作資料夾": config.BACKUP_WORK_DIR, "程式資料夾": BACKEND}


def require_separate(target: Path, formal: Iterable[Union[str, Path]] = (), *, product: bool = True) -> None:
    """target 是 real_folder() 的結果。和正式資料有任何重疊，或上層是某個服務的資料夾時停止。"""
    others: Dict[str, Path] = product_folders() if product else {}
    for path in formal:
        folder = real_folder(path, "指定的正式 storage")
        # 受保護資料夾預設在 storage 旁邊
        others |= {"指定的正式 storage": folder, "正式的受保護資料夾": folder.parent / ".photobooth-secrets"}
        refuse_overlap(target, others)
    refuse_overlap(target, others)
    _refuse_service_folder(target)


def _refuse_service_folder(target: Path) -> None:
    for part in (target, *target.parents):
        if any(os.path.lexists(part / name) for name in PRODUCT_FILES):
            raise UnsafePathError("測試資料夾在服務的資料夾裡面")


def refuse_overlap(target: Path, others: Dict[str, Path]) -> None:
    for name, other in others.items():
        if overlaps(target, other):
            raise UnsafePathError(f"測試資料夾和{name}重疊，沒有繼續")


# ── 標記與工作資料夾 ────────────────────────────────────────

def write_mark(folder: Union[Path, Held], kind: str, tool: str) -> None:
    if not isinstance(folder, Held):
        with Held(folder) as held:
            return write_mark(held, kind, tool)
    content = {"format": 1, "kind": kind, "tool": tool, "created": time.strftime("%Y-%m-%d %H:%M:%S %z"), "identity": list(folder.identity)}
    with folder.create(MARK) as file:
        file.write(json.dumps(content, ensure_ascii=False).encode())


@contextlib.contextmanager
def held_folder(path: Union[str, Path], what: str, check: Callable[[Path], None]) -> Iterator[Held]:
    """拿住資料夾之後才檢查位置：之後在裡面建立的內容，一定放在檢查過的這一個。"""
    folder = real_folder(path, what)
    try:
        held = Held(folder)
    except OSError as error:
        raise UnsafePathError(f"無法使用{what}（{type(error).__name__}）") from error
    with held:
        check(folder)
        if real_folder(folder, what) != folder or not held.at_path():
            raise UnsafePathError(f"{what}在檢查途中被調換，沒有繼續")
        yield held


def read_mark(folder: Path, kind: str) -> Optional[Dict[str, Any]]:
    """有效的標記；沒有、看不懂，或由別的資料夾複製過來時是 None。"""
    try:
        with Held(folder) as held:
            return _mark_in(held, kind)
    except OSError:
        return None


def _mark_in(held: Held, kind: str) -> Optional[Dict[str, Any]]:
    try:
        with held.open(MARK) as file:
            mark = json.loads(file.read(10_000))
        if mark["format"] == 1 and mark["kind"] == kind and mark["identity"] == list(held.identity):
            return mark
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def require_own_work(folder: Path, tool: str, *, fresh: bool) -> Path:
    """量測程序自己再確認一次：這是 tool 建立的工作資料夾，而且不在任何服務的資料夾裡。fresh：還沒有放過任何內容。"""
    folder = real_folder(folder, "測試工作資料夾")
    mark = read_mark(folder, "work")
    if not folder.name.startswith(WORK_PREFIX) or mark is None or mark["tool"] != tool or read_mark(folder.parent, "base") is None:
        raise UnsafePathError("這不是驗收工具建立的工作資料夾，沒有開始量測")
    refuse_overlap(folder, {"程式資料夾": BACKEND})
    _refuse_service_folder(folder)
    if fresh and os.listdir(folder) != [MARK]:
        raise UnsafePathError("工作資料夾已經使用過，沒有開始量測")
    return folder


def require_inside(root: Path, folders: Dict[str, Path]) -> None:
    """服務的程式實際使用的每一個位置（相對名稱 → 路徑），都必須剛好是工作資料夾裡的那一個，途中沒有連結。還沒有建立的不算問題。"""
    for name, path in folders.items():
        wanted = root.joinpath(*name.split("/"))
        if os.path.normcase(path) != os.path.normcase(wanted) or os.path.normcase(os.path.realpath(path)) != os.path.normcase(wanted):
            raise UnsafePathError("服務使用的資料夾沒有隔離，沒有開始量測")
        for part in (wanted, *wanted.parents):
            if part == root:
                break
            if os.path.lexists(part) and is_redirect(part):
                raise UnsafePathError("工作資料夾裡有連結，沒有開始量測")


def _only_mine(folder: Held) -> bool:
    """只有目前帳號能進入（Windows 另外允許 SYSTEM 與系統管理員）。讀不到權限時當成不是。"""
    if os.name == "nt":
        try:
            from app import windows_acl
            return windows_acl.problem(folder.path, directory=True) is None
        except (OSError, ImportError):
            return False
    info = os.fstat(folder.fd)
    return info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o077


def require_trusted_parents(folder: Path) -> Optional[str]:
    """測試資料夾與每一個上層資料夾由誰管理：其他帳號能調換工作資料夾，或無法判斷時停止。回傳仍然存在、需要告知的限制。"""
    if os.name == "nt":
        try:
            from app import windows_acl
            security, mine = windows_acl.read(folder), {windows_acl.SYSTEM_SID, windows_acl.ADMINISTRATORS_SID, windows_acl.current_user_sid()}
        except (OSError, ImportError) as error:
            raise UnsafePathError("讀不到測試資料夾的權限，無法確認由誰管理，沒有繼續") from error
        if security.owner not in mine:
            raise UnsafePathError("測試資料夾屬於其他帳號，沒有繼續。請用目前的帳號另外建立一個空的資料夾")
        if not security.entries or any(sid not in mine | {"S-1-3-0", "S-1-3-4"} for kind, sid in security.entries):  # 另外兩個代表建立者與擁有者
            return "其他帳號也能使用測試資料夾。工作資料夾本身只有目前帳號、SYSTEM 與系統管理員能進入，量測期間也不能被調換；沒有檢查更上層的資料夾"
        return None
    for part in (folder, *folder.parents):
        info = os.stat(part)
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid not in (0, os.geteuid()) or mode & 0o022 and not mode & stat.S_ISVTX:  # 有 sticky 的資料夾（例如 /tmp）只有擁有者能改名
            raise UnsafePathError("其他帳號可以調換測試資料夾或它的上層資料夾，沒有繼續。請改用只有目前帳號能寫入的位置")
    return None


class Ground:
    """量測期間的工作資料夾：拿住每一個資料夾，寫入之前確認都沒有被調換。

    Windows 拿住期間不能改名或調換。POSIX 沒有這種限制，所以工具自己的寫入都經過拿住的資料夾；服務的程式用一般路徑寫入，
    只能在每一次操作之前確認。工作資料夾只有目前帳號能進入，其他帳號不能調換裡面的內容。
    """

    def __init__(self, root: Path, storage: Path, incoming: Path, others: Iterable[Path]) -> None:
        self.held: List[Held] = []
        try:
            for path in (root.parent, root, storage, incoming):
                self.held.append(Held(path))
        except OSError as error:
            self.close()
            raise UnsafePathError(f"無法使用工作資料夾（{type(error).__name__}）") from error
        _base, self.root, self.storage, self.incoming = self.held
        if not _only_mine(self.root):
            self.close()
            raise UnsafePathError("其他帳號可以改變工作資料夾，沒有開始量測")
        self._waiting, self._lock = list(others), threading.Lock()  # 服務自己會建立的資料夾

    def check(self) -> None:
        with self._lock:  # 量測時有很多執行緒
            for path in list(self._waiting):  # 第一次出現時就拿住
                try:
                    self.held.append(Held(path))
                    self._waiting.remove(path)
                except FileNotFoundError:
                    continue
                except OSError as error:
                    raise UnsafePathError(f"工作資料夾裡的資料夾不能使用（{type(error).__name__}），已經停止") from error
            if not all(held.at_path() for held in self.held):  # 不見了也算
                raise UnsafePathError("工作資料夾被調換，已經停止")

    def close(self) -> None:
        for held in self.held:
            held.close()


def remove_work(folder: Path, formal: Iterable[Union[str, Path]] = ()) -> List[str]:
    """刪除一個測試工作資料夾；不是這些工具建立的就拋出 UnsafePathError。回傳沒有刪掉的錯誤種類。

    先拿住資料夾再確認，之後只刪除拿住的那一個：確認之後資料夾或上層被調換，也不會刪到別的內容。
    """
    folder = real_folder(folder, "測試工作資料夾")
    try:
        with Held(folder.parent) as base:
            with Held(folder, base) as work:
                base.require_same_mount(work)
                if not folder.name.startswith(WORK_PREFIX) or _mark_in(work, "work") is None or _mark_in(base, "base") is None:
                    raise UnsafePathError("這不是驗收工具建立的工作資料夾，沒有刪除")
                require_separate(folder, formal)
                if real_folder(folder, "測試工作資料夾") != folder or not (base.at_path() and work.at_path()):
                    raise UnsafePathError("測試工作資料夾在檢查途中被調換，沒有刪除")
                errors = work.empty(keep=MARK)  # 標記最後才刪：清理途中中斷時，下次仍然認得出來
                if errors:
                    return errors
                work.unlink(MARK)
            base.remove_child(folder.name, work.identity)
    except OSError as error:
        raise UnsafePathError(f"無法確認測試工作資料夾，已停止清理（{type(error).__name__}）") from error
    return []


_left_behind: List[str] = []  # 這次沒有刪除乾淨的工作資料夾：結束代碼不能是 0


def cleaned() -> bool:
    return not _left_behind


def _make_private(parent: Held, name: str) -> None:
    """建立時就只有目前帳號能進入，沒有先建立、再收緊權限的空檔。"""
    if os.name != "nt":
        return parent.make_folder(name)
    from app import windows_acl
    windows_acl.create_private_directory(parent.path / name)  # 上層資料夾拿住期間不能被調換


class Workspace:
    """--temp 底下自己建立的子資料夾。正常結束時刪除；失敗或中斷時保留，由 clean 指令或人工處理。"""

    def __init__(self, base: Union[str, Path], tool: str, formal: Iterable[Union[str, Path]] = ()) -> None:
        self.formal = list(formal)
        with held_folder(base, "測試資料夾", lambda folder: require_separate(folder, self.formal)) as held:
            self.base, self._identity = held.path, held.identity
            if limit := require_trusted_parents(held.path):
                print(f"⚠ 安全限制：{limit}", file=sys.stderr)
            if _mark_in(held, "base") is None:
                if held.names():
                    raise UnsafePathError("測試資料夾不是空的，也沒有測試標記。請另外建立一個空的資料夾")
                write_mark(held, "base", tool)
            name = f"{WORK_PREFIX}{tool}-{secrets.token_hex(6)}"
            self.folder = self.base / name
            _make_private(held, name)
            with Held(self.folder, held) as work:  # 從建立到拿住之間可能被調換：只標記沒有任何內容的資料夾，清理時才不會刪到別人的檔案
                if work.names() or not _only_mine(work) or not work.at_path():
                    raise UnsafePathError("剛建立的工作資料夾被調換，沒有使用")
                write_mark(work, "work", tool)

    def close(self, *, keep: bool) -> None:
        if keep:
            print(f"⚠ 沒有正常完成，測試工作資料夾保留在：{self.folder}\n"
                  "  確認不再需要後，執行 tools/acceptance.py clean --temp <測試資料夾> 刪除", file=sys.stderr)
            return
        try:
            errors = remove_work(self.folder, self.formal)
            if not errors:
                self._remove_base_mark()
        except UnsafePathError as error:
            errors = [str(error)]
        except OSError as error:
            errors = [type(error).__name__]
        if errors:
            _left_behind.append(self.folder.name)
            print(f"⚠ 工作資料夾沒有刪除乾淨（{'、'.join(sorted(set(errors)))}），請確認後手動刪除：{self.folder}", file=sys.stderr)

    def _remove_base_mark(self) -> None:
        """最後一個工作資料夾刪除之後，才移除測試資料夾的標記；只處理建立時的那一個資料夾。"""
        with Held(self.base) as held:
            if held.identity != self._identity:
                raise UnsafePathError("測試資料夾已經不是原本的那一個，沒有移除標記")
            if held.names() == [MARK] and _mark_in(held, "base") is not None:
                held.unlink(MARK)

    def __enter__(self) -> "Workspace":
        return self

    def __exit__(self, kind: Any, *_details: Any) -> None:
        self.close(keep=kind is not None)


# ── 磁碟預算 ────────────────────────────────────────────────

def reserve_bytes(total: int, wanted_gb: float = MIN_RESERVE_GB) -> int:
    """安全保留：磁碟的 5%，最少 2 GB、最多 20 GB；可以要求更多，不能更少。"""
    return int(max(min(total * 0.05, MAX_RESERVE_GB * GB), MIN_RESERVE_GB * GB, wanted_gb * GB))


class Budget(NamedTuple):
    files: int          # 預計建立的檔案數量
    photo_bytes: int    # 照片內容
    record_bytes: int   # 授權與歷史紀錄（含替換時的暫存檔與副本）
    report_bytes: int   # 報告與原始樣本
    seconds: float      # 預計執行時間
    peak_bytes: int     # 同時存在的最大暫存空間

    def describe(self, folder: Path, reserve_gb: float = MIN_RESERVE_GB) -> Dict[str, Any]:
        usage = shutil.disk_usage(folder)
        reserve = reserve_bytes(usage.total, reserve_gb)
        return {
            "預計建立的檔案數量": self.files, "照片內容 GB": round(self.photo_bytes / GB, 3), "授權及歷史紀錄 GB": round(self.record_bytes / GB, 3),
            "最大暫存空間 GB": round(self.peak_bytes / GB, 3), "報告及原始樣本 GB": round(self.report_bytes / GB, 3),
            "磁碟可用容量 GB": round(usage.free / GB, 3), "安全保留容量 GB": round(reserve / GB, 3),
            "預計執行時間（分鐘）": round(self.seconds / 60, 1),
            "空間足夠": usage.free - self.peak_bytes - self.report_bytes >= reserve,
        }


def show_budget(rows: Dict[str, Any]) -> None:
    print("執行前預估")
    for name, value in rows.items():
        print(f"  {name}：{('是' if value else '否') if isinstance(value, bool) else format(value, ',')}")


class DiskWatch:
    """執行期間持續確認剩餘空間；低於保留量時 low 變成 True，呼叫端停止新增負載並保存目前的結果。"""

    def __init__(self, folder: Path, reserve: int, interval: float = 0.5) -> None:
        self.folder, self.reserve, self.interval = folder, reserve, interval
        self.standing = 0  # 隨時可能發生的寫入（授權檔與歷史紀錄整份替換），一直算在內
        self._claimed, self._lock = 0, threading.Lock()
        self._low, self._done = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def low(self) -> bool:
        """一旦不足就不會恢復。"""
        return self._low.is_set()

    def check(self) -> bool:
        with self._lock:
            return not self._room(0)

    def room(self, size: int) -> bool:
        """再寫入 size 位元組，加上其他還沒寫完的之後仍然高於保留量；否則 low 變成 True。"""
        with self._lock:
            return self._room(size)

    def _room(self, size: int) -> bool:
        try:
            if shutil.disk_usage(self.folder).free - self._claimed - self.standing - size < self.reserve:
                self._low.set()
        except OSError:  # 讀不到容量時當成不足
            self._low.set()
        return not self.low

    def claim(self, size: int) -> bool:
        """先預留整個檔案的大小再開始寫：同時寫入的每一個都算在內。寫完才用 release() 放開，所以期間會多算一些，不會少算。"""
        with self._lock:
            if self._room(size):
                self._claimed += size
                return True
            return False

    def release(self, size: int) -> None:
        with self._lock:
            self._claimed -= size

    def need(self, size: int) -> None:
        if not self.room(size):
            raise LowSpaceError("剩餘空間低於安全保留，已經停止寫入")

    def _run(self) -> None:
        while not self.check() and not self._done.wait(self.interval):
            pass

    def __enter__(self) -> "DiskWatch":
        self.check()
        self._thread.start()
        return self

    def __exit__(self, *_details: Any) -> None:
        self._done.set()
        self._thread.join()


# ── 報告 ────────────────────────────────────────────────────

_LEAKS = {
    "網址": re.compile(r"\w+://|www\.", re.I),
    "網路位址": re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])|(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|(?:[0-9a-f]{1,4}:){3,}", re.I),
    "電子郵件": re.compile(r"[\w.+-]+@[\w-]+\.\w+"),
    "檔案路徑": re.compile(r"[A-Za-z]:[\\/]|\\\\|(?:^|[\s\"'：（(])/(?:\w+/)+"),
    "照片檔名": re.compile(r"[\w-]+\.(?:jpe?g|png|webp|hei[cf]|arw)\b", re.I),
    "憑證": re.compile(r"(?=[\w+/=-]*\d)(?=[\w+/=-]*[A-Za-z])[A-Za-z0-9_+/=-]{24,}|otpauth|bearer\s|(?:password|token|secret)\s*[=:]", re.I),
}
_COMMON_NAMES = {"admin", "administrator", "user", "root", "system", "runner", "localhost"}


def leak_in(text: str, known: Iterable[str] = ()) -> Optional[str]:
    """文字裡不該出現的內容是哪一種；沒有時 None。known：這次執行知道的取件碼。"""
    for kind, pattern in _LEAKS.items():
        if pattern.search(text):
            return kind
    return _identity_in(text, known)


def _identity_in(text: str, known: Iterable[str]) -> Optional[str]:
    if any(value in text for value in _dropped):
        return "環境變數的憑證"
    names = {socket.gethostname(), socket.gethostname().split(".")[0]}
    try:
        names.add(getpass.getuser())
    except (OSError, KeyError, ImportError):
        pass
    for name in names:
        if len(name) >= 3 and name.lower() not in _COMMON_NAMES and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I):
            return "主機或使用者名稱"
    codes = set(known)
    if codes and not codes.isdisjoint(re.findall(r"(?<![A-Za-z0-9])[A-Z0-9]{6,8}(?![A-Za-z0-9])", text)):
        return "取件碼"
    return None


class Text:
    """允許的文字欄位：長度有限，不含機密與識別資訊。"""

    def __init__(self, limit: int = 200) -> None:
        self.limit = limit

    def __call__(self, value: Any) -> bool:
        return isinstance(value, str) and len(value) <= self.limit and value.isprintable() and leak_in(value) is None


class Matches:
    def __init__(self, pattern: str) -> None:
        self.pattern = re.compile(pattern)

    def __call__(self, value: Any) -> bool:
        return isinstance(value, str) and self.pattern.fullmatch(value) is not None


class OneOf:
    def __init__(self, *values: Any) -> None:
        self.values = values

    def __call__(self, value: Any) -> bool:
        return value in self.values


class Each(NamedTuple):
    """名稱不固定、但符合規則的欄位。"""
    name: Callable[[Any], bool]
    value: Any


def number(value: Any) -> bool:
    return value is None or type(value) in (int, bool) or type(value) is float and math.isfinite(value)


def admit(value: Any, schema: Any, where: str = "報告") -> None:
    """value 只含有 schema 列出的欄位，而且每個值都符合規則；否則拋出 ReportError。欄位可以少，不能多。"""
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            raise ReportError(f"{where}的格式不正確，沒有產生報告")
        for name, item in value.items():
            if name not in schema:
                raise ReportError(f"{where}含有沒有列出的欄位，沒有產生報告")
            admit(item, schema[name], f"{where}的「{name}」")
    elif isinstance(schema, Each):
        if not isinstance(value, dict) or not all(schema.name(name) for name in value):
            raise ReportError(f"{where}的格式或欄位名稱不正確，沒有產生報告")
        for item in value.values():
            admit(item, schema.value, where)
    elif isinstance(schema, list):
        if not isinstance(value, list):
            raise ReportError(f"{where}的格式不正確，沒有產生報告")
        for item in value:
            admit(item, schema[0], where)
    elif not schema(value):
        raise ReportError(f"{where}含有不允許的內容，沒有產生報告")


_AGAIN = re.compile(r"[1-9][0-9]{0,3}", re.ASCII)


def is_case(value: Any) -> bool:
    """登記過的編號（E0 是全部環境項目，P 是全部效能項目），可以再加上第幾次執行（1 到 9999）。不接受其他文字：編號也會成為報告的檔名，英文字母與數字可能剛好是取件碼。"""
    import acceptance_rules as rules
    code, separator, again = value.partition("-") if isinstance(value, str) else ("", "", "")
    return (code in rules.CASES or code in rules.PERFORMANCE or code in ("E0", "P")) and (not separator or _AGAIN.fullmatch(again) is not None)


HEADER = {
    "資料來源": OneOf(*ORIGINS.values()), "工具": Matches(r"[a-z_]+"), "工具版本": Matches(r"[\d.]+"), "Commit SHA": Matches(r"[0-9a-f]{40}|無法確認"),
    "Commit 來源": OneOf("程式資料夾的 Git 紀錄", "由操作者提供", "無法確認"), "程式內容雜湊": Matches(r"[0-9a-f]{64}"), "負載設定雜湊": Matches(r"[0-9a-f]{64}"), "測試案例編號": is_case,
    "報告編號": Matches(r"[0-9a-f]{16}"), "驗收批次": Matches(r"[0-9a-f]{32}|沒有"), "執行裝置編號": Matches(r"[0-9a-f]{32}|沒有"), "受測主機編號": Matches(r"[0-9a-f]{32}|沒有"),
    "環境": Each(Text(20), lambda value: number(value) or Text(120)(value)),
    "開始時間": Matches(r"[\d: +-]+"), "執行秒數": number, "作業系統": Text(), "Python": Matches(r"[\w.+]+"), "測試規模": Text(), "負載參數": Each(Text(40), lambda value: number(value) or Text()(value)),
}


def _git_commit() -> Optional[str]:
    """不執行 git（正式主機不一定有），直接讀取紀錄。"""
    try:
        git = BACKEND.parent / ".git"
        if git.is_file():
            git = (git.parent / git.read_text(encoding="utf-8").split(":", 1)[1].strip()).resolve()
        head = (git / "HEAD").read_text(encoding="ascii").strip()
        common = (git / (git / "commondir").read_text(encoding="ascii").strip()).resolve() if (git / "commondir").exists() else git
        if head.startswith("ref: "):
            name = head[5:]
            if (common / name).exists():
                head = (common / name).read_text(encoding="ascii").strip()
            else:
                packed = (common / "packed-refs").read_text(encoding="ascii").splitlines()
                head = next(line.split()[0] for line in packed if line.endswith(f" {name}"))
        return head if re.fullmatch(r"[0-9a-f]{40}", head) else None
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def code_digest(root: Path = BACKEND) -> str:
    """服務與驗收工具的程式內容。換行統一之後計算，Windows 與 Linux 取出的版本結果相同。"""
    digest = hashlib.sha256()
    for path in sorted((path for name in ("app", "tools", "benchmarks") for path in (root / name).rglob("*") if path.suffix in (".py", ".json")),
                       key=lambda path: path.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def settings_digest(path: Optional[Path] = None) -> str:
    """負載設定檔的內容；省略時是 benchmarks/load_profiles.json。"""
    try:
        return hashlib.sha256((path or BACKEND / "benchmarks" / "load_profiles.json").read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    except OSError as error:
        raise AcceptanceError(f"讀不到負載設定檔（{type(error).__name__}）") from error


class Report:
    """一份驗收報告：標頭固定，內容的欄位由各工具的 schema 決定。"""

    def __init__(self, tool: str, args: argparse.Namespace, scale: str, load: Optional[Dict[str, Any]] = None) -> None:
        self._started = time.monotonic()
        self.batch: Any = None
        settings = settings_digest(getattr(args, "profiles", None))
        identity: Dict[str, Any] = {"驗收批次": "沒有", "執行裝置編號": "沒有", "受測主機編號": "沒有", "環境": {}}
        if folder := getattr(args, "batch", None):
            from acceptance_batch import Batch
            if args.origin == SIMULATED:
                raise AcceptanceError("模擬資料不能放進驗收批次。正式驗收要加上 --origin")
            self.batch = Batch(folder, getattr(args, "formal_storage", ()))
            identity = self.batch.header(args.origin, settings)
        elif args.origin != SIMULATED and getattr(args, "report", None):
            raise AcceptanceError("正式主機、測試機與外部裝置的報告要用 --batch 指定驗收批次，才不會和其他主機的結果混在一起。先執行 tools/acceptance_batch.py")
        found = _git_commit()
        commit = found or args.commit
        self.header: Dict[str, Any] = {
            "資料來源": ORIGINS[args.origin], "工具": tool, "工具版本": VERSION, "Commit SHA": commit or "無法確認",
            "Commit 來源": "程式資料夾的 Git 紀錄" if found else "由操作者提供" if commit else "無法確認", "程式內容雜湊": code_digest(),
            "負載設定雜湊": settings, "報告編號": secrets.token_hex(8), **identity,
            "測試案例編號": args.case, "開始時間": time.strftime("%Y-%m-%d %H:%M:%S %z"), "作業系統": f"{platform.system()} {platform.release()}（{platform.version()[:60]}）" if os.name == "nt" else f"{platform.system()} {platform.release()}",
            "Python": platform.python_version(), "測試規模": scale, "負載參數": load or {},
        }

    def save(self, folder: Union[str, Path], content: Dict[str, Any], schema: Dict[str, Any], lines: Sequence[str],
             known: Iterable[str] = (), formal: Iterable[Union[str, Path]] = (), apart: Iterable[Held] = ()) -> List[Path]:
        """寫成 JSON 與文字兩份，都不覆寫既有檔案。先檢查內容，不符合時一份都不寫。不上傳到任何地方。

        apart：不能和報告放在一起、已經拿住的資料夾（案例的金鑰與快照）。
        """
        self.header["執行秒數"] = round(time.monotonic() - self._started, 1)
        full = {"標頭": self.header, **content}
        if not is_case(self.header["測試案例編號"]):
            raise ReportError("測試案例編號沒有登記，沒有產生報告")
        admit(full, {"標頭": HEADER, **schema})
        head = [f"{name}：{value}" for name, value in self.header.items() if name not in ("負載參數", "環境")]
        head += [f"環境：{'；'.join(f'{name} {value}' for name, value in self.header['環境'].items())}"] if self.header["環境"] else []
        text = "\n".join([f"【{self.header['資料來源']}】", *head, "", *lines, "", f"【{self.header['資料來源']}】"]) + "\n"
        machine = json.dumps(full, ensure_ascii=False, indent=1)
        known = set(known)
        if kind := next(filter(None, (leak_in(line, known) for line in lines)), None) or _identity_in(machine, known):
            raise ReportError(f"報告含有{kind}，沒有產生報告")
        # 檔名有批次與報告編號：內容損壞時，仍然知道它是不是這個批次的
        name = f"{self.header['工具']}-{self.header['測試案例編號']}-{time.strftime('%Y%m%d-%H%M%S')}-{self.batch.run[:8] if self.batch else SIMULATED}-{self.header['報告編號']}"
        written = []
        if self.batch:
            import acceptance_evidence
            self.batch.require_same(self.header["負載設定雜湊"])  # 量測期間也不能改變
            with _held_report(folder, formal, apart):  # 先確認可以寫入，再登記
                self.batch.register(self.header, machine.encode(), acceptance_evidence.outcomes(full), acceptance_evidence.broken(full))
        with _held_report(folder, formal, apart) as target:
            for suffix, body in ((".json", machine), (".txt", text)):
                with target.create(name + suffix) as file:
                    file.write(body.encode())
                written.append(target.path / (name + suffix))
        return written


_ANY_TEXT = Text()


def _admit_any(value: Any) -> bool:
    if isinstance(value, dict):
        return all(_ANY_TEXT(name) and _admit_any(item) for name, item in value.items())
    if isinstance(value, list):
        return all(map(_admit_any, value))
    return number(value) or _ANY_TEXT(value)


def raw_target(path: Path, formal: Iterable[Union[str, Path]] = ()) -> Path:
    """--json 的檔案：資料夾的限制和報告相同，不覆寫任何既有的檔案或連結。"""
    if path.suffix.lower() != ".json":
        raise UnsafePathError("完整結果的檔名必須是 .json")
    target = report_folder(path.parent, formal) / path.name
    if os.path.lexists(target):
        raise AcceptanceError("完整結果的檔案已存在，不覆寫")
    return target


def save_raw(path: Path, content: Dict[str, Any], formal: Iterable[Union[str, Path]] = ()) -> Path:
    """量測的完整結果：只能是數字與一般文字，內容的檢查和報告相同。"""
    if not _admit_any(content) or _identity_in(body := json.dumps(content, ensure_ascii=False, indent=2), ()):
        raise ReportError("完整結果含有不允許的內容，沒有寫入")
    target = raw_target(path, formal)
    with _held_report(target.parent, formal) as folder:
        try:
            with folder.create(target.name) as file:
                file.write(body.encode())
        except FileExistsError as error:
            raise AcceptanceError("完整結果的檔案已存在，不覆寫") from error
    return target


def _held_report(folder: Union[str, Path], formal: Iterable[Union[str, Path]], apart: Iterable[Held] = ()) -> Any:
    def check(found: Path) -> None:
        require_separate(found, formal)
        for other in apart:
            if not other.at_path() or overlaps(found, other.path):
                raise UnsafePathError("報告資料夾和案例資料夾重疊，或案例資料夾被調換：對照金鑰不能和報告放在一起")
    formal, apart = list(formal), list(apart)
    return held_folder(folder, "報告資料夾", check)


def report_folder(folder: Union[str, Path], formal: Iterable[Union[str, Path]] = ()) -> Path:
    """報告放在操作者指定、和服務資料分開的既有資料夾。"""
    target = real_folder(folder, "報告資料夾")
    require_separate(target, formal)
    return target


def add_report_options(parser: argparse.ArgumentParser, case: str, *, origins: Sequence[str] = (SIMULATED, TEST_MACHINE, FORMAL_HOST)) -> None:
    parser.add_argument("--report", type=Path, help="報告存放在哪個既有的資料夾（不能在服務的資料夾裡）")
    parser.add_argument("--case", type=_case, default=case, required=not case, help="測試案例編號，見 docs/acceptance.md")
    parser.add_argument("--origin", choices=list(origins), default=SIMULATED, help="在哪裡執行；沒有指定時報告標示為模擬")
    parser.add_argument("--batch", type=Path, help="驗收批次的資料夾；正式主機、測試機與外部裝置的報告必須加上，見 tools/acceptance_batch.py")
    parser.add_argument("--commit", type=_sha, help="程式資料夾沒有 Git 紀錄時，由操作者提供完整的 Commit SHA")


def add_safety_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--formal-storage", type=Path, action="append", default=[], help="這台主機上正式服務的 storage；可以重複。測試資料夾和它重疊時停止")


def _sha(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise argparse.ArgumentTypeError("必須是 40 位的 Commit SHA")
    return text


def _case(text: str) -> str:
    if text and not is_case(text):  # 不印出內容：可能是誤貼的檔名或取件碼
        raise argparse.ArgumentTypeError("沒有這個測試案例編號，見 docs/acceptance.md")
    return text


def run_number(text: str) -> str:
    if not _AGAIN.fullmatch(text):
        raise argparse.ArgumentTypeError("第幾次執行是 1 到 9999 的數字")
    return text


def run_name(text: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9]{1,20}", text):
        raise argparse.ArgumentTypeError("只能用英文字母與數字")
    return text


def photo_mark(text: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{8}", text):
        raise argparse.ArgumentTypeError("照片代號是報告裡的 8 個字元")
    return text


def run(main: Callable[[], int]) -> int:
    """工具的共同入口：說明錯誤原因，並傳回對應的結束代碼。"""
    sys.dont_write_bytecode = True  # 唯讀檢查不能在程式資料夾留下 __pycache__
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    drop_credentials()
    try:
        code = main()
        return code if code or cleaned() else FAILED
    except AcceptanceError as error:
        print(f"✗ {error}", file=sys.stderr)
        return error.exit_code
    except KeyboardInterrupt:
        print("✗ 已中斷，不能算通過", file=sys.stderr)
        return 130


# ── 測試安裝 ────────────────────────────────────────────────

def mark_test_install(storage: Path, formal: Sequence[Path]) -> Path:
    """把還沒有使用過的 storage 標記為測試安裝。標記之後才能用 make_test_photos.py 放入照片。

    只憑指令的參數分不出兩個路徑有沒有寫反，所以另外看內容：要標記的必須完全沒有使用過（沒有任何檔案、使用權紀錄或受保護資料夾），
    指定的正式 storage 必須真的是服務的資料夾（有服務的檔案，或就是這份程式自己使用的）。任何一項無法確認就停止。
    """
    target = test_storage(storage, formal, marked=False)
    if read_mark(target, "install") is not None:
        return target
    own = product_folders()["storage"]
    for path in formal:
        folder = real_folder(path, "指定的正式 storage")
        if not any((folder / name).is_file() for name in PRODUCT_FILES) and not (own.exists() and _identity(own) == _identity(folder)):
            raise UnsafePathError("指定的正式 storage 沒有服務的檔案，無法確認它是正式的。請確認路徑有沒有寫反")
    if _used(target):
        raise UnsafePathError("這個 storage 已經使用過（有檔案、使用權紀錄或受保護資料夾），不能標記為測試安裝。請在第一次啟動之前標記")
    with held_folder(target, "測試安裝的 storage", lambda found: require_separate(found, formal)) as held:
        if held.names() and _used(target):
            raise UnsafePathError("這個 storage 在檢查途中出現檔案，沒有標記")
        write_mark(held, "install", "acceptance")
    return target


def _used(storage: Path) -> bool:
    from app import config, storage_lock
    if os.path.lexists(storage_lock.lock_file(storage)) or os.path.lexists(storage.parent / config.MFA_SECRETS_DIR.name) \
            or os.path.lexists(storage.parent / ".photobooth-secrets"):
        return True

    def failed(error: OSError) -> None:
        raise UnsafePathError(f"無法確認 storage 有沒有使用過（{type(error).__name__}）") from error
    for folder, folders, files in os.walk(storage, onerror=failed):
        if files or any(is_redirect(Path(folder) / name) for name in folders):
            return True
    return False


def test_storage(storage: Path, formal: Sequence[Path], *, marked: bool = True) -> Path:
    """標記之外，還要確認它和指定的正式 storage 是不同的資料夾。"""
    target = real_folder(storage, "測試安裝的 storage")
    if target.name != "storage":
        raise UnsafePathError("請指定測試安裝的 storage 資料夾本身")
    if not formal:
        raise UnsafePathError("沒有指定正式 storage，無法確認兩者分開")
    for path in formal:
        folder = real_folder(path, "指定的正式 storage")
        if overlaps(target, folder) or overlaps(target.parent, folder):
            raise UnsafePathError("測試安裝和正式 storage 重疊，沒有繼續")
        if read_mark(folder, "install"):
            raise UnsafePathError("指定的正式 storage 有測試標記，兩者可能寫反了")
    if marked and read_mark(target, "install") is None:
        raise UnsafePathError("這個 storage 沒有測試安裝的標記，或標記是由別處複製來的")
    return target


def _clean(args: argparse.Namespace) -> int:
    base = real_folder(args.temp, "測試資料夾")
    if read_mark(base, "base") is None:
        raise UnsafePathError("這個資料夾沒有測試標記，沒有刪除任何內容")
    left = 0
    for entry in sorted(os.scandir(base), key=lambda entry: entry.name):
        folder = Path(entry.path)
        if not entry.is_dir(follow_symlinks=False) or read_mark(folder, "work") is None:
            continue
        if not args.yes:
            print(f"可以刪除：{entry.name}")
            continue
        errors = remove_work(folder)
        left += bool(errors)
        print(f"{'沒有刪除乾淨' if errors else '已刪除'}：{entry.name}")
    if not args.yes:
        print("確認後加上 --yes 才會刪除")
    return FAILED if left else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="驗收工具的共用指令")
    sub = parser.add_subparsers(dest="command", required=True)
    clean = sub.add_parser("clean", help="列出或刪除中斷後留下的測試工作資料夾")
    clean.add_argument("--temp", type=Path, required=True)
    clean.add_argument("--yes", action="store_true", help="真的刪除")
    matrix = sub.add_parser("matrix", help="列出全部驗收項目與判定規則（Markdown）")
    matrix.add_argument("--reports", type=Path, help="依這個資料夾裡的報告填入結果；要和 --batch 一起使用")
    matrix.add_argument("--batch", type=Path, help="驗收批次的資料夾：只採用這個批次的結果")
    install = sub.add_parser("mark-test-install", help="把空的測試安裝標記為可以放入測試照片")
    install.add_argument("--storage", type=Path, required=True)
    install.add_argument("--formal-storage", type=Path, action="append", required=True)
    args = parser.parse_args()
    if args.command == "clean":
        return _clean(args)
    if args.command == "mark-test-install":
        mark_test_install(args.storage, args.formal_storage)
        print("已標記為測試安裝")
        return 0
    import acceptance_rules
    if bool(args.reports) != bool(args.batch):
        parser.error("--reports 與 --batch 要一起使用")
    found = None
    if args.reports:
        import acceptance_batch
        import acceptance_summary
        summary = acceptance_summary.summarize(args.reports, acceptance_batch.Batch(args.batch))
        found = summary.rows
        print(f"採用 {len(summary.accepted)} 份報告；無效的有 {len(summary.invalid)} 份。是否具備送審條件請看 acceptance_batch.py summary", file=sys.stderr)
    print(acceptance_rules.markdown(found), end="")
    return 0


if __name__ == "__main__":
    sys.modules.setdefault("acceptance", sys.modules["__main__"])
    sys.exit(run(main))
