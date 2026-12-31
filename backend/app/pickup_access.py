"""取件授權：哪一個取件碼現在能領哪一張照片。所有公開取件入口與 LINE 都由 locate() 判斷。

資料保存在 storage/pickup_access.json，另有兩份紀錄在受保護資料夾（pickup_records.py），用來發現它遺失或被換成舊的。
啟動、還原與異常時怎麼決定，在 pickup_recovery.py；這裡負責目前的狀態與每一種變更的寫入順序：

- 收緊（刪除、停用、暫停）：記憶體立刻生效，再依序寫入歷史碼紀錄、授權檔、確認紀錄。寫到一半中斷時仍然是收緊的。
- 放寬（開放、確認照片）：全部寫入成功才生效。最後才寫確認紀錄；它沒有寫到，下次啟動就當作沒有開放過。
- 補發：原本的取件碼先停用（同收緊），新的在確認紀錄寫入後才算數。中斷時最多只有舊碼停用，不會多出能用的碼。
- 新照片：授權檔寫入後生效。
- 期限：到期當下就拒絕，再由 check_expiry() 寫成「已過期」（同收緊），之後時間調回來也不會恢復。縮短與整場停用同收緊；
  建立場次、延長與移動同放寬，但附上變更前的期限與狀態，中斷時全部回到原狀，不會讓原本有效的照片暫停。

變更都在執行緒裡進行（app.intake_gate 內），以 _lock 排隊；讀取直接看目前的 _data，不必等待。
取件碼、指紋與授權內容不寫入日誌與操作紀錄。
"""

import functools
import hashlib
import json
import logging
import os
import stat
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from app import auth, config, file_times, gallery_restore, persistence, pickup_arrivals, pickup_clock, pickup_data, pickup_records, pickup_recovery, private_dir, thumbnails
from app.pickup_arrivals import Arrival
from app.pickup_data import Data
from app.pickup_records import Entry, Guard, Ledger

logger = logging.getLogger(__name__)

_HASH_CHUNK_BYTES = 1024 * 1024
DELETED, REPLACED = pickup_records.DELETED, pickup_records.ENDED  # end() 的原因


Hashed = Tuple[str, pickup_data.FileInfo]  # (SHA-256, 讀取當時的檔案資訊)


class UnavailableError(RuntimeError):
    """取件授權資料讀不到：不分取件碼，全部暫停取件。"""


class ChangedError(RuntimeError):
    """資料和管理員看到的已經不同，沒有做任何改變；訊息可直接顯示。"""


class TermsRequiredError(ChangedError):
    """不知道原本有沒有期限：要由 admin 指定期限，或明確選擇不限期限。"""


class NotSavedError(OSError):
    """已經停用，但寫不進磁碟；重新啟動後可能恢復。"""


class NotConfirmedError(NotSavedError):
    """寫入和復原都失敗：磁碟上的結果不明，不可當成成功，也不可說成沒有執行。"""


class Revoked(NamedTuple):
    revoked: int             # 這次停用的張數
    already: int             # 原本就已經停用的張數
    problem: Optional[str]   # 已經停用但還沒有保存到磁碟的說明；全部保存時是 None
    names: List[str]         # 這次才停用的照片；重新送出的要求沒有，不能再改變其他設定


class Reissue(NamedTuple):
    """可以補發的一張照片。"""
    photo_id: str
    grant_id: str
    reopening: bool         # 目前不能取件：補發等於重新開放，每次都要再次驗證
    done: Optional[Dict[str, Any]]  # 同一個要求已經完成過（瀏覽器沒有收到回應而重送）時，照片目前的狀態與取件碼


class Issued(NamedTuple):
    code: Optional[str]
    created: bool


_lock = threading.RLock()
_data = Data()
_guard: Optional[Guard] = None
_ledger: Ledger = Ledger.new(complete=True)  # 和磁碟上的相同
_problem: Optional[str] = None  # 讀不到授權資料的原因；有值時不寫入任何檔案
_checked_at: Dict[str, float] = {}  # photo_id → 上次因為有人取件而核對內容的時間
_unrecorded: List[Entry] = []   # 歷史碼紀錄已滿之後刪除的照片的碼：只在這次執行期間記得，不再發給別的照片
_unsaved = False                # 收緊的變更還沒寫進磁碟
_unconfirmed = False             # 其中包含結果不明的補發或開放
_private_dir_lost = False
_change_time: Optional[bool] = None  # 照片資料夾的改變時間能不能用；None 是還沒檢查或無法檢查
# pickup_codes 登記：(移除的檔名, 新增的 檔名 → 取件碼)，更新查表並寫 photo_codes.json
_project: Callable[[Iterable[str], Dict[str, str]], None] = lambda removed, added: None
_found_expired: Callable[[], None] = lambda: None  # lifecycle 登記：有人取件時先發現到期，提早執行 check_expiry()


def on_change(project: Callable[[Iterable[str], Dict[str, str]], None]) -> None:
    global _project
    _project = project


def on_expired(wake: Callable[[], None]) -> None:
    global _found_expired
    _found_expired = wake


# ── 判斷 ───────────────────────────────────────────────────

def _photo_path(photo: Dict[str, Any]) -> Path:
    return config.INCOMING_DIR / photo["file"]


def _stat(path: Path) -> pickup_data.FileInfo:
    """不是一般檔案時回傳 None；不存在或讀不到時拋出 OSError。"""
    info = path.stat()
    return (info.st_size, info.st_mtime_ns, file_times.changed_at(path, info)) if stat.S_ISREG(info.st_mode) else None


def _unchanged(photo: Dict[str, Any], info: pickup_data.FileInfo) -> bool:
    """檔案和授權當時是同一個，之後也沒有被寫入或換掉。"""
    return info is not None and (photo["size"], photo["mtime_ns"], photo.get("changed_ns")) == info


def locate(code: str) -> Optional[Path]:
    """這個取件碼現在可以領的照片；不能取件時一律回傳 None，不透露原因。資料讀不到時拋出 UnavailableError。"""
    if _problem is not None:
        raise UnavailableError(config.PICKUP_UNAVAILABLE_DETAIL)
    data = _data
    grant_id = data.by_code.get(code)
    if grant_id is None:
        return None
    refusal = data.refusal(grant_id, pickup_clock.read())
    if refusal is not None:
        if refusal == pickup_data.EXPIRED and data.grants[grant_id]["state"] == pickup_data.ACTIVE:
            _found_expired()  # 已經拒絕；寫入在背景進行，客人不必等磁碟
        return None
    photo = data.photos[data.grants[grant_id]["photo_id"]]
    path = _photo_path(photo)
    try:
        path.resolve().relative_to(config.INCOMING_DIR.resolve())
        info = _stat(path)
    except (OSError, ValueError):
        return None
    if not _unchanged(photo, info):
        return None  # 檔案可能被換掉：check_now() 或 check_photos() 核對內容之前先不給，免得客人領到別人的照片
    return path


def still_allowed(code: str, path: Path) -> bool:
    """讀完照片、送出之前再確認一次：取件碼不會重複使用，所以仍然找到同一個檔案，就是同一筆授權，而且檔案沒有被換掉。"""
    try:
        return locate(code) == path
    except UnavailableError:
        return False


def intake_open() -> bool:
    """現在收到的照片能不能直接取件；手機自拍的客人當場就要用，不能時不受理。"""
    if _problem is not None:
        return False
    data = _data
    terms = pickup_recovery.intake_terms(data)
    return "state" not in terms and pickup_data.refuse_by_time(data.sessions[terms["session_id"]]["until"], pickup_clock.read()) is None


def arrival() -> Arrival:
    """現在到達的照片屬於哪一個場次、是不是已經超過期限；之後發碼時以這裡為準。"""
    terms = pickup_recovery.intake_terms(_data)
    return Arrival(terms["session_id"] or "", terms.get("reason") == pickup_data.LATE, int(pickup_clock.read().now))


def same_arrival(arrivals: Sequence[Arrival]) -> Optional[Arrival]:
    """同一個檔名在處理完之前又出現過：可能已經換成另一張照片。期間收件方式改變過時分不出是哪一張，當成無法確認。"""
    if len({(arrived.session_id, arrived.late) for arrived in arrivals}) > 1:
        return Arrival("", False, arrivals[-1].at)
    return arrivals[-1] if arrivals else None


def note_arrival(filename: str, arrived: Optional[Arrival]) -> Optional[Arrival]:
    """記下還沒有取件碼的檔案是什麼時候到達的，回傳發碼時要用的。用過期限的主機會寫檔。

    同一個檔案以第一次的紀錄為準；檔名相同但檔案不同時，收件方式沒有變過才算數，見 same_arrival()。
    """
    known = pickup_arrivals.find(filename)
    if has_photo(filename) or arrived is None and known is None:
        return arrived
    info, arrived = _file_info(filename), arrived or arrival()
    if known:
        arrived = known.arrival if known.same_file(info) else same_arrival([known.arrival, arrived])
    pickup_arrivals.note(filename, arrived, info, save=_data.limited is not False)
    return arrived


def rename_photo(path: Path, target: Path) -> None:
    """程式把還沒有取件碼的照片改名：到達紀錄跟著檔案。"""
    before = _file_info(path.name)
    path.rename(target)
    pickup_arrivals.renamed(path.name, before, target.name, _file_info(target.name))


def saved() -> bool:
    """目前的授權已經在磁碟上。還沒有時不可改寫 photo_codes.json：它可能是唯一還有取件碼的檔案。"""
    return _problem is None and not _unsaved


def problem() -> Optional[str]:
    return _problem


def has_photo(filename: str) -> bool:
    return filename in _data.by_file


def known_files() -> Set[str]:
    return set(_data.by_file)


def code_used(code: str) -> bool:
    """正在使用，或以前發過：不能再發給別的照片。"""
    return code in _data.by_code or _ledger.find(code) is not None or _ledger.fingerprint(code) in {entry[0] for entry in _data.to_record + _unrecorded} \
        or pickup_records.find_elsewhere(_data.other_records, code) is not None


def history_complete() -> bool:
    return _ledger.complete and not _data.history_gap


def codes_awaiting_upgrade() -> Dict[str, str]:
    """等待確認來源的既有取件碼。確認之前 photo_codes.json 繼續留著它們：退回舊版時不會被重新發碼。"""
    data = _data
    return {data.photos[data.grants[grant_id]["photo_id"]]["file"]: data.grants[grant_id]["code"]
            for grant_id in data.awaiting_upgrade() if data.grants[grant_id]["code"]}


def usable_codes() -> Dict[str, str]:
    return {} if _problem else dict(_data.usable())


# ── 寫入 ───────────────────────────────────────────────────

def _write_access(data: Data) -> None:
    if _guard is None and data.upgrade == pickup_data.PENDING:
        _write_guard(data, pickup_records.MIGRATING)  # 只留下授權檔時，下次啟動會當成確認紀錄遺失
    data.record_key = _ledger.encoded_key()
    persistence.atomic_write_text(config.PICKUP_ACCESS_FILE, data.encode())
    persistence.sync_dir(config.PICKUP_ACCESS_FILE.parent)


def _write_guard(data: Data, state: str = pickup_records.COMPLETE) -> None:
    global _guard
    # 待補記的也算：授權檔之後遺失時，看得出歷史紀錄少了
    history = _ledger.count() + len(data.to_record) + pickup_records.count_others(data.other_records)
    guard = Guard(state, data.store_id, data.restrictions, data.openings, history, data.intake, data.limited, data.ended_sessions())
    if guard != _guard:
        pickup_records.write_guard(guard)
        _guard = guard


def _save_new(data: Data, *, held: bool = False) -> None:
    """不影響既有授權的變更。held：新的照片先暫停；要計入停用次數，授權檔退回較早的副本時才看得出來。"""
    global _data, _unsaved
    data.undo_terms = {}  # 上次放寬已經完成，之後不能再回到它之前
    data.restrictions += held
    if held:
        try:
            _write_access(data)
            _data = data
            _write_guard(data)
        except private_dir.PrivateDirError as exc:
            _data, _unsaved = data, True
            logger.error("✗ 取件授權的確認紀錄無法保存，稍後會再試：%s", exc)
        return
    _write_access(data)
    if _guard is None or _guard.state != pickup_records.COMPLETE:
        _write_guard(data)
    _data = data


def _write_ledger(data: Data, entries: List[Entry]) -> None:
    """連同之前沒能寫入的一起寫；data.to_record 在下次寫授權檔時才從磁碟移除，重複記入的結果相同。"""
    global _ledger
    ledger = (_ledger if history_complete() else _ledger.as_incomplete()).with_entries(data.to_record + entries)
    if data.other_records:
        ledger = ledger.with_others(data.other_records)
    pickup_records.write_ledger(ledger)
    _ledger, data.to_record, data.other_records = ledger, [], {}


def _start_limits(data: Data) -> None:
    """第一次設定期限之前，先在受保護資料夾留下「用過限時取件」：之後授權檔遺失也看得出來。"""
    global _ledger
    if not data.notice_limits():
        return
    if not _ledger.limited:
        ledger = _ledger.with_limited(True)
        try:
            pickup_records.write_ledger(ledger)
        except pickup_records.LedgerFullError as exc:
            raise OSError(str(exc)) from exc
        _ledger = ledger
    pickup_clock.start()


def _record_history(data: Data, entries: List[Entry]) -> None:
    """寫不進去時不擋停用：改和授權一起保存（data.to_record），之後再試，並註明歷史不完整、改發較長的取件碼。

    呼叫的人接著寫入授權檔；授權檔也寫不進去時才是沒有保存。
    """
    global _ledger, _unrecorded
    if not entries and not data.other_records:
        return
    try:
        try:
            _write_ledger(data, entries)
        except pickup_records.LedgerFullError:
            # 已滿時只和授權一起保存永遠不能再用的碼：刪除照片的碼會一直累積，而且還原後本來就要由 admin 開放
            _unrecorded = _unrecorded + [entry for entry in entries if entry[1] not in pickup_records.PERMANENT]
            entries = [entry for entry in entries if entry[1] in pickup_records.PERMANENT]
            # 舊紀錄都留著。不完整也要寫在歷史紀錄本身，只寫在授權檔時，授權檔遺失就看不出來
            incomplete = _ledger.as_incomplete()
            pickup_records.write_ledger(incomplete)
            _ledger = incomplete
            raise
    except (private_dir.PrivateDirError, pickup_records.LedgerFullError) as exc:
        data.history_gap = True
        data.to_record = data.to_record + entries
        logger.error("✗ 取件碼沒能記入歷史紀錄：%s。新的取件碼改用 8 碼；已停用的 %d 筆改和授權一起保存，之後再試", exc, len(data.to_record))


def _save_tighter(data: Data, entries: List[Entry], removed: Iterable[str]) -> None:
    global _data, _unsaved
    data.restrictions += 1
    data.undo_terms = {}  # 上次放寬已經完成：確認紀錄之後退回舊的副本時，不能蓋掉這次的收緊
    _data = data
    try:
        _record_history(data, entries)
        _write_access(data)
        _write_guard(data)
    except (OSError, private_dir.PrivateDirError) as exc:
        _unsaved = True
        raise NotSavedError(f"已經停用取件，但無法保存（{getattr(exc, 'strerror', None) or exc}）；系統會自動再試，保存之前重新啟動可能恢復") from exc
    finally:
        _project_or_warn(removed, {})


def _not_confirmed(message: str) -> NotConfirmedError:
    """磁碟上的結果不明：記憶體維持停用或暫停，並由 retry_save() 繼續寫回，直到確定沒有完成。"""
    global _unsaved, _unconfirmed
    _unsaved = _unconfirmed = True
    return NotConfirmedError(message)


def _put_back_guard() -> bool:
    """確認紀錄寫入失敗時，檔案可能已經換成新的，只是沒有同步：寫回原本的次數，下次啟動才不會把沒有完成的開放當成完成。"""
    try:
        if _guard is not None:
            pickup_records.write_guard(_guard)
        return _guard is not None
    except private_dir.PrivateDirError:
        return False


def _save_looser(data: Data, opened: List[str], reopened: List[Entry], undo: Optional[Dict[str, Dict[str, Any]]] = None, *,
                 keep_terms: bool = False) -> None:
    """opened 在確認紀錄寫入之前都不算數，所以任何一步失敗或斷電，重新啟動後仍是暫停。

    undo：photo_id → 確認之前的照片紀錄；沒有完成時照片回到那個狀態，仍然等待逐張確認。
    keep_terms：改變的是期限。沒有完成時回到原本的期限與狀態，不把 opened 暫停：其中有些原本就可以取件。
    其他開放沒有完成時維持暫停，同時指定的期限也不算數。
    """
    global _data
    before = _data
    if before.upgrade == pickup_data.CONFIRMED:
        data.upgrade = None  # 已經算數；之後的開放中斷時不要回到等待確認
    data.openings, data.opening = max(before.openings, _guard.openings if _guard else 0) + 1, [] if keep_terms else opened
    data.undo, data.undo_terms = undo or {}, before.terms_before(data)
    if data.to_record:  # 剛開放的碼不能在之後補記成已刪除
        grants = [data.grants[grant_id] for grant_id in opened]  # 確認修正版時，已停用的照片也在裡面，沒有取件碼
        used = {_ledger.fingerprint(grant["code"]) for grant in grants if grant["code"] and grant["state"] == pickup_data.ACTIVE}
        data.to_record = [entry for entry in data.to_record if entry[0] not in used or entry[1] in pickup_records.PERMANENT]
    not_opened = True  # 理由同 _save_reissued()
    try:
        _start_limits(data)
        _write_access(data)
        if reopened:
            _write_ledger(data, reopened)
        not_opened = False
        _write_guard(data)
    except (OSError, private_dir.PrivateDirError, pickup_records.LedgerFullError) as exc:
        back = before.copy()
        back.openings, back.opening, back.undo, back.undo_terms = data.openings, [], {}, {}
        _data = back
        not_opened = not_opened or _put_back_guard()
        try:
            _write_access(back)
        except OSError as failed:
            if not not_opened:
                raise _not_confirmed(f"沒有{'改變任何期限' if keep_terms else '開放任何取件'}，但磁碟上的結果無法確認（{failed.strerror or failed}）；重新啟動後可能變成{'已經改變' if keep_terms else '開放'}。系統會自動寫回，請先排除磁碟問題，不要重新啟動服務") from exc
            logger.error("✗ 開放取件失敗，而且無法寫回原本的授權資料；確認紀錄沒有更新，重新啟動後仍是暫停")
        raise OSError(f"無法保存，沒有{'改變任何期限' if keep_terms else '開放任何取件'}（{getattr(exc, 'strerror', None) or exc}）") from exc
    _data = data
    codes = [(data.photos[data.grants[grant_id]["photo_id"]]["file"], data.grants[grant_id]["code"]) for grant_id in opened]
    clock = pickup_clock.read()
    _project_or_warn([], {name: code for (name, code), grant_id in zip(codes, opened) if data.refusal(grant_id, clock) is None})


def _save_reissued(before: Data, ended: Data, data: Data, entries: List[Entry], filename: str, grant_id: str, chosen: bool) -> None:
    """ended 是只停用舊碼的資料，data 再加上新的授權。舊碼立刻失效；新碼在確認紀錄寫入之前不算數。

    chosen：admin 另外指定了期限；沒有完成時期限也不算數，下次要重新指定。
    """
    global _data, _unsaved
    if before.upgrade == pickup_data.CONFIRMED:
        ended.upgrade = data.upgrade = None  # 理由同 _save_looser()
    ended.restrictions = data.restrictions = before.restrictions + 1
    ended.openings = data.openings = max(before.openings, _guard.openings if _guard else 0) + 1
    ended.opening, ended.undo, data.opening, data.undo = [], {}, [grant_id], {}
    ended.undo_terms = {}
    data.undo_terms = {"intake": data.intake, "sessions": {}, "grants": [[[pickup_data.HELD, None, None, None, None], [grant_id]]]} if chosen else {}
    _data = ended
    not_issued = True  # 確認紀錄寫入失敗時，檔案可能已經換成新的，新碼就算數了
    try:
        _record_history(data, entries)
        _start_limits(data)
        ended.history_gap, ended.to_record, ended.other_records = data.history_gap, data.to_record, data.other_records
        _write_access(data)
        not_issued = False
        _write_guard(data)
    except (OSError, private_dir.PrivateDirError) as exc:
        reason = getattr(exc, "strerror", None) or exc
        not_issued = not_issued or _put_back_guard()
        try:
            _write_access(ended)
            not_issued = True
            _write_guard(ended)
        except (OSError, private_dir.PrivateDirError):
            _unsaved = True
            if not not_issued:
                raise _not_confirmed(f"無法確認補發的結果（{reason}）。新的取件碼沒有交出，但重新啟動後可能出現在照片卡片上；"
                                    "系統會自動寫回，請先排除磁碟問題，不要重新啟動服務；之後重新整理，以卡片上的狀態為準") from exc
            raise NotSavedError(f"沒有補發新的取件碼。原本的取件碼已經停用，但無法保存（{reason}）；系統會自動再試，保存之前重新啟動可能恢復") from exc
        finally:
            _project_or_warn([filename], {})
        raise NotSavedError(f"無法保存，沒有補發新的取件碼（{reason}）；原本的取件碼已經停用，請稍後再補發一次") from exc
    _data = data
    _project_or_warn([filename], {filename: data.grants[grant_id]["code"]})


def _project_or_warn(removed: Iterable[str], added: Dict[str, str]) -> None:
    """photo_codes.json 是副本，寫不進去不影響目前的判斷，下次啟動會重新產生。"""
    try:
        _project(removed, added)
    except OSError as exc:
        logger.error("✗ photo_codes.json 無法更新：%s", exc)


def retry_save() -> bool:
    """停用沒有保存成功時再試一次；回傳是否已經全部保存。"""
    global _unsaved, _unconfirmed
    with _lock:
        if _unsaved and _problem is None:
            try:
                _write_access(_data)
                _write_guard(_data)
            except (OSError, private_dir.PrivateDirError) as exc:
                logger.error("✗ 取件授權仍然無法保存：%s", exc)
                return False
            _unsaved = _unconfirmed = False
            _project_or_warn([], {})
            logger.warning("✓ 先前沒有保存的取件授權已經保存")
        if not _unsaved and _problem is None and (_data.to_record or _data.other_records) and not _ledger.full():
            _retry_history()
        return not _unsaved


def _retry_history() -> None:
    """補記先前沒能寫進歷史紀錄的碼。失敗時它們仍然和授權一起保存，不影響停用。"""
    global _data
    data = _data.copy()
    data.undo_terms = {}
    try:
        _write_ledger(data, [])
        _write_guard(data)
    except (private_dir.PrivateDirError, pickup_records.LedgerFullError):
        return
    _data = data
    logger.warning("✓ 先前沒能記入歷史紀錄的取件碼已經補記")


# ── 照片的收件與刪除 ────────────────────────────────────────

def _file_info(name: str, folder: Optional[Path] = None) -> pickup_data.FileInfo:
    try:
        return _stat((folder or config.INCOMING_DIR) / name)
    except (OSError, ValueError):
        return None


def _hash_file(path: Path) -> Optional[Hashed]:
    """(SHA-256, 檔案資訊)；讀取途中檔案有變動時回傳 None，下次再算。"""
    before = _stat(path)
    with open(path, "rb") as source:
        digest = hashlib.sha256()
        while chunk := source.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return (digest.hexdigest(), before) if before is not None and before == _stat(path) else None


def issue(filenames: Iterable[str], new_code: Callable[[Data], str], *, existing: bool = False, with_hash: bool = False,
          confirmed: Optional[Hashed] = None, arrived: Optional[Arrival] = None) -> Dict[str, Issued]:
    """為還沒有授權的照片建立識別碼、授權與取件碼，全部只寫入一次；寫入失敗時一個都不保留。

    existing：啟動或還原後資料夾裡原有的照片。剛重建或還原時不能確認它們的來源，先暫停；用過期限的主機見 _origin()。
    with_hash：順便計算內容雜湊；一次很多張時留給背景，不拖慢啟動。
    arrived：照片到達當時的 arrival()；處理期間切換或延長了場次時，仍然照到達時判斷。
    confirmed：admin 確認過的 (雜湊, 檔案資訊)。之後又被換掉的檔案和它不符，不能取件，並由背景檢查發現。
    """
    global _data
    with _lock:
        before = _data
        if _problem is not None:
            return {name: Issued(None, False) for name in filenames}
        data, result, added, origin, held = before.copy(), {}, {}, None, False
        terms = pickup_recovery.intake_terms(data, arrived)
        if existing and data.hold_unrecorded:
            terms = {"session_id": None, "state": pickup_data.HELD, "reason": data.hold_unrecorded}
        elif existing and data.limited is not False and data.upgrade != pickup_data.PENDING:
            origin = functools.partial(_origin, data)
        now = int(time.time())
        for name in dict.fromkeys(filenames):
            if known := data.current(name):
                result[name] = Issued(data.grants[known[1]]["code"], False)
                continue
            info, digest = _file_info(name), None
            if hashed := confirmed or (_hash_file(config.INCOMING_DIR / name) if with_hash and info else None):
                digest, info = hashed
            if origin:
                terms, arrived = origin(name, info)
            held |= "state" in terms
            code = new_code(data)
            photo = pickup_data.new_photo(name, info, digest, arrived.at if arrived else pickup_recovery.received_at(name, info))
            data.add(photo, pickup_data.new_grant(pickup_data.new_id(), code, issued_at=now, **terms))
            result[name] = Issued(code, True)
            if "state" not in terms and data.refusal(data.by_code[code], pickup_clock.read()) is None:
                added[name] = code
        if existing:
            data.hold_unrecorded = None
        if not any(item.created for item in result.values()) and data.hold_unrecorded == before.hold_unrecorded:
            return result
        _save_new(data, held=held)
        try:
            if added:
                _project([], added)
        except Exception:
            _data = before
            _write_access(before)
            raise
        pickup_arrivals.forget(result)
        return result


def _origin(data: Data, name: str, info: pickup_data.FileInfo) -> Tuple[Dict[str, Any], Optional[Arrival]]:
    """啟動時還沒有取件碼的照片：能確認是同一個檔案，就照到達當時判斷；否則先暫停，由 admin 指定期限，不套用現在的收件方式。"""
    known = pickup_arrivals.find(name)
    if known and known.same_file(info) and _change_time:
        return pickup_recovery.intake_terms(data, known.arrival), known.arrival
    return ({"session_id": None, "state": pickup_data.HELD, "reason": pickup_data.RESTARTED if known else pickup_data.UNSEEN},
            known.arrival if known else None)


def end(filenames: Iterable[str], reason: str = DELETED) -> None:
    """照片已經不在（或被另一張取代）：結束授權，取件碼記入歷史，不再發給其他照片。"""
    with _lock:
        if _problem is not None:
            return
        data = _data.copy()
        photo_ids = [data.by_file[name] for name in dict.fromkeys(filenames) if name in data.by_file]
        if not photo_ids:
            return
        entries, ended = [], data.ended_grants() if len(data.grants) > len(data.photos) else {}
        for photo_id in photo_ids:
            current = data.grant_of[photo_id]
            entries += _ledger.grant_entries(photo_id, {**ended.get(photo_id, {}), current: data.grants[current]}, data.photos[photo_id]["sha256"])
            code = data.grants[data.grant_of[photo_id]]["code"]
            if code:
                entries.append(_ledger.entry(code, reason, photo_id, data.photos[photo_id]["sha256"]))
        names = [data.photos[photo_id]["file"] for photo_id in photo_ids]
        data.drop_photos(photo_ids)
        _save_tighter(data, entries, names)


def clear() -> None:
    """所有照片都已刪除（系統重置、清除上一場活動）：取件碼記入歷史，授權檔移除，收件政策回到不限期限。"""
    global _data, _ledger, _unrecorded, _unsaved, _unconfirmed
    with _lock:
        if _problem is not None:
            raise OSError(_problem)
        entries = [_ledger.entry(code, pickup_records.DELETED, _data.grants[grant_id]["photo_id"]) for code, grant_id in _data.by_code.items()]
        for grant_id, grant in _data.grants.items():
            entries += _ledger.grant_entries(grant["photo_id"], {grant_id: grant})
        ledger = _ledger.with_entries(_data.to_record + entries).with_others(_data.other_records)
        ledger.complete = history_complete()  # 沒記到的碼只註明在授權檔裡，授權檔移除之前要留下來
        data = Data(_data.store_id, dict(pickup_data.UNLIMITED_POLICY))
        data.limited = _data.limited  # 重置不會讓之後的資料遺失變成「從來沒有期限」
        data.restrictions, data.openings = _data.restrictions + 1, _data.openings
        try:
            try:
                pickup_records.write_ledger(ledger)
            except pickup_records.LedgerFullError as exc:  # 舊紀錄全部留著，只註明不完整；之後改發 8 碼
                logger.error("✗ %d 個取件碼沒能記入歷史紀錄：%s", len(entries), exc)
                data.to_record = [entry for entry in _data.to_record + entries if entry[1] in pickup_records.PERMANENT]
                data.other_records = _data.other_records
                data.history_gap = bool(data.to_record or data.other_records)
                _unrecorded = _unrecorded + entries
                ledger = _ledger.as_incomplete()
                pickup_records.write_ledger(ledger)
            _ledger = ledger
            waiting = bool(data.to_record or data.other_records)
            if waiting:  # 已停用的碼只剩授權檔記得：留著授權檔，裡面沒有照片
                _write_access(data)
            _write_guard(data, pickup_records.COMPLETE if waiting else pickup_records.EMPTY)  # 之後才移除授權檔，中斷時不會被當成遺失
        except private_dir.PrivateDirError as exc:
            raise OSError(f"取件碼無法記入歷史紀錄：{exc}") from exc
        names, _data, _unsaved, _unconfirmed = list(_data.by_file), data, False, False
        if not waiting:
            config.PICKUP_ACCESS_FILE.unlink(missing_ok=True)
        _project(names, {})


# ── 檢查照片內容 ────────────────────────────────────────────

def check_photos(stop: Callable[[], bool]) -> bool:
    """發現被覆蓋的照片並暫停取件，再補算舊照片的內容雜湊。回傳是否還有沒算完的。在背景執行緒定期呼叫。

    沒有雜湊的舊照片，檔案有任何變動就無法確認是不是同一張，一樣暫停；修改時間變了但內容相同則照常取件。
    """
    data = _data
    if _problem is not None:
        return False
    deadline = time.monotonic() + config.PICKUP_CHECK_BATCH_SECONDS
    updates: Dict[str, Dict[str, Any]] = {}
    suspects, unhashed = [], []
    try:
        with os.scandir(config.INCOMING_DIR) as found:
            present = [entry for entry in found if entry.name in data.by_file]
    except OSError as exc:
        logger.warning("無法檢查照片檔案：%s", exc)
        return False
    for entry in present:
        photo_id = data.by_file[entry.name]
        photo = data.photos[photo_id]
        if change := photo.get("changed"):  # 等待確認期間又被換掉：admin 看到的縮圖與版本要跟著更新
            info = _file_info(entry.name)
            if info and not _unchanged(change, info):
                updates[photo_id] = {"changed": _change(info, None)}
            continue
        try:
            if _listed_unchanged(photo, entry) or _unchanged(photo, info := _stat(_photo_path(photo))):  # Windows 的資料夾清單可能是舊的
                if photo["sha256"] is None:
                    unhashed.append((photo_id, photo))
            elif photo["sha256"] is None:
                updates[photo_id] = {"changed": _change(info, None)}
            else:
                suspects.append((photo_id, photo))
        except OSError:
            continue
    more = False
    for photo_id, photo in suspects + unhashed:
        if stop() or time.monotonic() > deadline:
            more = True
            break
        try:
            updates |= _compare(photo_id, photo)
        except OSError:
            continue
        time.sleep(config.PICKUP_CHECK_PAUSE_SECONDS)
    if updates:
        _apply(data, updates)
    return more


def _listed_unchanged(photo: Dict[str, Any], entry: "os.DirEntry[str]") -> bool:
    """只用資料夾清單比對。Windows 的清單沒有改變時間，逐張查詢 20,000 張太慢：留給客人取件時的 check_now()。"""
    info = entry.stat()
    changed_ns = photo.get("changed_ns") if os.name == "nt" else info.st_ctime_ns
    return _unchanged(photo, (info.st_size, info.st_mtime_ns, changed_ns))


def needs_check(code: str) -> Optional[str]:
    """取件碼有效，但檔案和授權當時不完全相同時，回傳要核對內容的 photo_id。"""
    data = _data
    grant_id = data.by_code.get(code)
    if _problem is not None or grant_id is None or data.refusal(grant_id, pickup_clock.read()) is not None:
        return None
    photo_id = data.grants[grant_id]["photo_id"]
    info = _file_info(data.photos[photo_id]["file"])
    return photo_id if info and not _unchanged(data.photos[photo_id], info) else None


def check_now(code: str) -> None:
    """客人來取件時，立刻核對那一張：內容相同就更新基準，不同就暫停。只有檔案改變過才讀檔，每次改變最多讀一次。

    在 pickup_codes 的專用執行緒執行，不需要 intake_gate：呼叫它的請求會等到做完，還原與重置則等所有請求結束才開始。
    """
    photo_id = needs_check(code)
    if photo_id is None:
        return
    now = time.monotonic()
    if now < _checked_at.get(photo_id, 0) + config.PICKUP_RECHECK_SECONDS:
        return  # 檔案一直在改變：等它穩定，不要每個請求都重新讀一次
    if len(_checked_at) >= config.PICKUP_STATUS_LIST_LIMIT:
        for known in [known for known, at in _checked_at.items() if at + config.PICKUP_RECHECK_SECONDS <= now]:
            del _checked_at[known]
    _checked_at[photo_id] = now
    data = _data
    photo = data.photos.get(photo_id)
    try:
        if photo and (updates := _compare(photo_id, photo)):
            _apply(data, updates)
    except OSError as exc:  # 讀不到就維持不能取件；暫停沒有保存成功時，背景會再試
        logger.warning("照片內容無法核對，或結果無法保存：%s", getattr(exc, "strerror", None) or exc)


def _change(info: pickup_data.FileInfo, sha256: Optional[str]) -> Dict[str, Any]:
    return {"at": int(time.time()), **pickup_data.file_fields(info), "sha256": sha256}


def _compare(photo_id: str, photo: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    hashed = _hash_file(_photo_path(photo))
    if hashed is None:
        return {}
    sha256, info = hashed
    if photo["sha256"] is None and not _unchanged(photo, info) or photo["sha256"] not in (None, sha256):
        return {photo_id: {"changed": _change(info, sha256)}}
    return {photo_id: {"sha256": sha256, **pickup_data.file_fields(info)}}


def _apply(seen: Data, updates: Dict[str, Dict[str, Any]]) -> None:
    with _lock:
        data = _data.copy()
        # 計算期間已經被刪除、確認過或還原的照片，以現在的紀錄為準
        current = {photo_id: change for photo_id, change in updates.items() if data.photos.get(photo_id) is seen.photos[photo_id]}
        if not current:
            return
        for photo_id, change in current.items():
            data.change_photo(photo_id, **change)
            if "changed" in change:  # 版本前進：之前看到的停用、開放與批次清單要重新看過
                data.change_grant(data.grant_of[photo_id])
        changed = [data.photos[photo_id]["file"] for photo_id, change in current.items() if "changed" in change]
        # 換掉的照片，確認時要看到現在的內容；換掉又換回來的，縮圖可能是中間那一張的
        for name in changed + [seen.photos[photo_id]["file"] for photo_id, change in current.items()
                               if "changed" not in change and change["changed_ns"] != seen.photos[photo_id].get("changed_ns")]:
            try:
                thumbnails.delete_photo_thumbs(name)
            except OSError as exc:
                logger.warning("縮圖刪除失敗: %s（%s）", name, exc)
        if not changed:
            _save_new(data)
            return
        logger.warning("⚠ %d 張照片的檔案被換掉，已暫停取件，等待 admin 確認：%s", len(changed), "、".join(changed[:5]))
        _save_tighter(data, [], changed)


# ── 到期 ───────────────────────────────────────────────────

def check_expiry() -> int:
    """把確定到期的寫成「已過期」，回傳照片張數。在背景定期呼叫；重複執行或中斷後再執行的結果相同。

    先保存目前時間再寫授權檔：寫到一半斷電，而且重新啟動後時間偏早時，仍然看得出時間不對，不會恢復取件。
    """
    with _lock:
        if _problem is not None:
            return 0
        data = _data
        clock = pickup_clock.tick(data.has_pending_limits())
        if clock.problem == pickup_clock.BEHIND:
            return 0  # 時間往回調過：全部先拒絕，不記為過期
        sessions, grants = data.due(clock.certain)
        if not sessions and not grants:
            return 0
        pickup_clock.save(clock)
        data = data.copy()
        data.expire(sessions, grants)
        names = [data.photos[data.grants[grant_id]["photo_id"]]["file"] for grant_id in grants]
        logger.info("取件期限已到：%d 個場次、%d 張照片", len(sessions), len(grants))
        _save_tighter(data, [], names)
        return len(grants)


# ── 停用與補發 ──────────────────────────────────────────────

_REVOKE_CHANGED = "照片的取件狀態已經和畫面上不同，沒有停用任何取件。請重新整理後再試一次"


def check_revoke(targets: Dict[str, str]) -> Dict[str, str]:
    """這次要停用的 檔名 → grant_id。targets：檔名 → 畫面上看到的版本（photo_state 的 pickup_version）。

    任何一張和管理員看到的不同就整批拒絕。同一個要求重新送出時，全部都已經停用、版本剛好是停用之前的那一個：
    結果相同，不再停用任何一張。只有一部分如此就是別人改過，一樣拒絕。
    """
    _require_available()
    data, wanted, repeated = _data, {}, False
    for name, seen in targets.items():
        known = data.current(name)
        grant = data.grants[known[1]] if known else None
        if known and _open_token(data, [known[1]]) == seen:
            if grant["state"] != pickup_data.REVOKED:
                wanted[name] = known[1]
        elif known and grant["state"] == pickup_data.REVOKED and _token([(known[1], grant["version"] - 1)]) == seen:
            repeated = True
        else:
            raise ChangedError(_REVOKE_CHANGED)
    if repeated and wanted:
        raise ChangedError(_REVOKE_CHANGED)
    return wanted


def _file_seen(photo: Dict[str, Any]) -> bool:
    """檔案和紀錄相同，或確定已經不在（照樣可以停用）。讀不到、不是一般檔案時無法確認，拒絕。"""
    try:
        info = _stat(_photo_path(photo))
    except FileNotFoundError:
        return True
    except (OSError, ValueError) as exc:
        raise ChangedError(f"照片檔案讀不到，無法確認是不是畫面上的那一張（{getattr(exc, 'strerror', None) or exc}）。沒有停用任何取件") from exc
    if info is None:
        raise ChangedError(_REVOKE_CHANGED)
    return _unchanged(photo.get("changed") or photo, info)


def _notice_replaced(grant_ids: Dict[str, str]) -> None:
    """背景還沒檢查到的檔案改變先核對：內容不同時授權的版本會前進，之前看到的清單就不能再用。"""
    data, updates = _data, {}
    for name, grant_id in grant_ids.items():
        if grant_id not in data.grants:  # 剛剛被刪除
            raise ChangedError(_REVOKE_CHANGED)
        photo_id = data.grants[grant_id]["photo_id"]
        photo = data.photos[photo_id]
        if _file_seen(photo):
            continue
        info = _file_info(name)
        try:
            found = {photo_id: {"changed": _change(info, None)}} if photo.get("changed") else _compare(photo_id, photo)
        except OSError as exc:
            raise ChangedError(_REVOKE_CHANGED) from exc
        updates |= found
    if updates:
        try:
            _apply(data, updates)
        except NotSavedError as exc:  # 已經暫停；背景會再試著保存
            logger.warning("照片被換掉的紀錄沒有保存：%s", exc)


def revoke(targets: Dict[str, str]) -> Revoked:
    """停用取件：單張與批次共用，日後整場停用也由這裡執行。立刻生效；照片檔案不變，停用的碼永遠不能再用。"""
    _notice_replaced(check_revoke(targets))  # 可能要讀整個檔案，不佔住鎖
    with _lock:
        wanted = check_revoke(targets)
        if not all(_file_seen(_data.photos[_data.by_file[name]]) for name in wanted):
            raise ChangedError(_REVOKE_CHANGED)
        already, problem = len(targets) - len(wanted), None
        if wanted:
            data, entries = _data.copy(), []
            for grant_id in wanted.values():
                entries += _end_code(data, grant_id, pickup_data.MANUAL)
            try:
                _save_tighter(data, entries, wanted)
            except NotSavedError as exc:
                problem = str(exc)
        elif not retry_save():  # 上一次還沒有保存成功：重複執行也不能說已經完成
            problem = "已經停用取件，但仍然無法保存；系統會自動再試，保存之前重新啟動可能恢復"
        return Revoked(len(wanted), already, problem, list(wanted))


def _end_code(data: Data, grant_id: str, reason: str) -> List[Entry]:
    grant = data.grants[grant_id]
    entries = [_ledger.entry(grant["code"], pickup_records.ENDED, grant["photo_id"], data.photos[grant["photo_id"]]["sha256"])] \
        if grant["code"] else []
    data.revoke(grant_id, reason)
    return entries


def check_reissue(filename: str, seen: str, terms: Optional[pickup_data.Terms] = None) -> Reissue:
    """能不能為這張照片補發；seen 是畫面上看到的版本。terms 只用在必須另外指定期限的照片。"""
    _require_available()
    data, clock = _data, pickup_clock.read()
    known = data.current(filename)
    if known is None:
        raise ChangedError("找不到這張照片的取件紀錄，沒有補發。請重新整理後再試一次")
    photo_id, grant_id = known
    grant, refusal = data.grants[grant_id], data.refusal(grant_id, clock)
    if refusal is None and grant["replaces"] and _token([(grant["replaces"], grant.get("replaces_version"))]) == seen:
        return Reissue(photo_id, grant_id, False, _state_of(data, filename))
    if _open_token(data, [grant_id]) != seen:
        raise ChangedError("這張照片的取件狀態已經和畫面上不同，沒有補發。請重新整理後再試一次")
    if data.photos[photo_id].get("changed"):
        raise ChangedError("這張照片的檔案被換掉了，請先確認是原照片的修正版還是另一張照片，再補發")
    if _reissue_needs_terms(data, grant):
        if terms is None:
            raise TermsRequiredError("這張照片的場次已經整場停用，或無法確認原本的取件期限。請先指定新的取件期限，再補發")
        check_terms(terms)
        return Reissue(photo_id, grant_id, True, None)
    if terms is not None:
        raise ChangedError("這張照片已經有取件期限，補發不會改變它。請重新整理後再試一次")
    if data.over(grant, clock.now):
        raise ChangedError("這張照片的取件已經過期。補發不會延長期限，新的取件碼也不能使用，所以沒有補發")
    if refusal == pickup_data.CLOCK:
        raise ChangedError("主機時間異常，無法確認取件期限，所以沒有補發。請先確認主機時間")
    if data.limit_unknown(grant):
        raise ChangedError("找不到這張照片所屬的場次，無法確認原本的取件期限，所以沒有補發")
    return Reissue(photo_id, grant_id, refusal is not None, None)


def _require_same_file(photo_id: str) -> None:
    """新的取件碼只能給確定是同一張的照片：檔案有任何改變時，先核對內容。"""
    photo = _data.photos[photo_id]
    try:
        if not _unchanged(photo, _stat(_photo_path(photo))) and (updates := _compare(photo_id, photo)):
            _apply(_data, updates)
        photo = _data.photos[photo_id]
        if not photo.get("changed") and _unchanged(photo, _stat(_photo_path(photo))):
            return
    except NotSavedError:
        raise
    except OSError as exc:
        raise ChangedError("照片檔案讀不到，沒有補發。請確認照片還在，再試一次") from exc
    raise ChangedError("這張照片的檔案剛剛被換掉，沒有補發。請重新整理後確認照片，再試一次")


def reissue(filename: str, seen: str, new_code: Callable[[Data], str], reopening: bool,
            terms: Optional[pickup_data.Terms] = None) -> Dict[str, Any]:
    """補發一個新的取件碼，原本的永久失效。沿用原本的照片、場次與期限，整場停用後的補發則用 terms。reopening：這次已經為「重新開放」再次驗證。

    回傳補發當時的 photo_state()；之後其他人又停用或補發時，呼叫的人可以看出來。
    """
    with _lock:
        plan = check_reissue(filename, seen, terms)
        if plan.done:
            _require_same_file(plan.photo_id)
            return check_reissue(filename, seen).done
        if plan.reopening and not reopening:
            raise ChangedError("這張照片剛剛變成不能取件，補發需要重新驗證。沒有補發，請再試一次")
        if not retry_save():
            raise NotSavedError("先前停用的取件還沒有保存到磁碟，沒有補發。請檢查磁碟空間後再試一次")
        _require_same_file(plan.photo_id)
        before, ended = _data, _data.copy()
        code = new_code(before)
        entries = [] if before.grants[plan.grant_id]["state"] == pickup_data.REVOKED else _end_code(ended, plan.grant_id, pickup_data.REISSUED)
        data = ended.copy()
        _save_reissued(before, ended, data, entries, filename, data.replace_grant(
            plan.grant_id, code, int(time.time()), before.grants[plan.grant_id]["version"], terms), terms is not None)
        return _state_of(_data, filename)


# ── 管理員的確認 ────────────────────────────────────────────

def check_terms(terms: pickup_data.Terms) -> None:
    """admin 指定的期限：要在未來，最長是場次可以設定的最晚期限。None 是明確選擇不限期限。"""
    if terms["until"] is None:
        return
    now = _require_clock()
    if terms["until"] <= now:
        raise ChangedError("取件期限必須晚於現在，沒有做任何變更")
    if terms["until"] > latest_end(now) + config.PICKUP_GRACE_HOURS_MAX * 3600:
        raise ChangedError("取件期限太久了，最長是一年後再加 30 天。沒有做任何變更")


def latest_end(now: float) -> int:
    """場次結束時間最晚可以設定到的時間：一年後的同一天（2 月 29 日算到 2 月 28 日）。"""
    today = datetime.fromtimestamp(now, timezone.utc)
    day = 28 if (today.month, today.day) == (2, 29) else today.day
    return int(today.replace(year=today.year + 1, day=day).timestamp())


def _require_clock() -> float:
    """設定期限時採用的現在時間；和取件判斷相同，不直接看主機時間。"""
    clock = pickup_clock.read()
    if clock.problem is not None:
        raise ChangedError("主機時間異常，現在不能設定取件期限。請先檢查主機時間並確認")
    return clock.now


def _reissue_needs_terms(data: Data, grant: Dict[str, Any]) -> bool:
    return data.needs_terms(grant) or data.session_revoked(grant) and grant["state"] == pickup_data.REVOKED


def _openable(data: Data) -> Dict[str, str]:
    """可以直接開放的 檔名 → grant_id：暫停中、還有取件碼，檔案沒有等待確認、知道所屬的場次，而且期限還沒過。"""
    now = pickup_clock.read().now
    return {photo["file"]: data.grant_of[photo_id] for photo_id, photo in data.photos.items()
            if not photo.get("changed") and _can_open(data, data.grants[data.grant_of[photo_id]], now)}


def _can_open(data: Data, grant: Dict[str, Any], now: float) -> bool:
    """期限已過的開放了也不能取件：要先延長場次、移到其他場次或指定期限。"""
    return grant["state"] == pickup_data.HELD and bool(grant["code"]) and not data.limit_unknown(grant) and not data.over(grant, now)


def _by_source(data: Data) -> Tuple[Dict[str, str], Dict[str, str]]:
    """可以開放的分成 (一般的, 等待確認是第一次升級的)：「全部開放」與升級確認各管各的。

    超過期限才收到的照片，場次延長之後也不包含在「全部開放」：要逐張開放，或選取後移動場次。
    """
    openable, waiting = _openable(data), set(data.awaiting_upgrade())
    return ({name: grant_id for name, grant_id in openable.items()
             if grant_id not in waiting and data.grants[grant_id]["reason"] != pickup_data.LATE},
            {name: grant_id for name, grant_id in openable.items() if grant_id in waiting})


def _require_available() -> None:
    if _problem is not None:
        raise ChangedError(f"取件授權資料無法使用：{_problem}")


def _open_token(data: Data, grant_ids: Iterable[str]) -> str:
    """代表「這些授權的這個版本」。管理員看到之後，照片換了、刪除了或另外處理過，就會不同；不能由它推出識別碼。"""
    return _token(sorted((grant_id, data.grants[grant_id]["version"]) for grant_id in grant_ids))


def _token(versions: List[Tuple[str, int]]) -> str:
    return hashlib.sha256(json.dumps(versions).encode()).hexdigest()[:32]


def _need_terms(data: Data, grant_ids: Iterable[str]) -> List[str]:
    return [grant_id for grant_id in grant_ids if data.needs_terms(data.grants[grant_id])]


def _check_chosen(data: Data, grant_ids: Iterable[str], terms: Optional[pickup_data.Terms]) -> None:
    """所有開放入口共用：不知道期限的照片沒有指定期限就不能開放，也沒有預設值。"""
    count = len(_need_terms(data, grant_ids))
    if count and terms is None:
        raise TermsRequiredError(f"有 {count} 張照片無法確認原本的取件期限。請指定取件期限，或明確選擇不限期限；沒有開放任何取件")
    if terms is not None:
        check_terms(terms)


def check_open(filenames: Optional[List[str]], token: str, terms: Optional[pickup_data.Terms] = None) -> List[str]:
    """這次會開放的授權；和管理員看到的不同時拒絕。只有暫停中的才會開放，已撤銷與已過期的不受影響。

    terms 只套用在無法確認原本期限的照片；其他的維持原本的期限。
    """
    _require_available()
    data = _data
    openable = _by_source(data)[0] if filenames is None else _openable(data)
    chosen = list(openable.values()) if filenames is None else [openable[name] for name in dict.fromkeys(filenames) if name in openable]
    if not chosen or _open_token(data, chosen) != token:
        raise ChangedError("暫停中的照片已經和畫面上不同，沒有開放任何取件。請重新整理後再試一次")
    _check_chosen(data, chosen, terms)
    return chosen


def open_held(filenames: Optional[List[str]], token: str, terms: Optional[pickup_data.Terms] = None) -> int:
    with _lock:
        chosen = check_open(filenames, token, terms)
        return _open(_data.copy(), chosen, terms)


def check_upgrade(token: str, terms: Optional[pickup_data.Terms] = None) -> List[str]:
    """確認第一次升級時會開放的授權；和管理員看到的不同，或已經不需要確認時拒絕。"""
    _require_available()
    data = _data
    waiting = list(_by_source(data)[1].values())
    if data.upgrade != pickup_data.PENDING or _open_token(data, waiting) != token:
        raise ChangedError("等待確認的照片已經和畫面上不同，沒有開放任何取件。請重新整理後再試一次")
    if terms is None:  # 沒有照片時也要選：收件方式跟著它決定
        raise TermsRequiredError("請指定這些照片的取件期限，或明確選擇不限期限；沒有開放任何取件")
    _check_chosen(data, waiting, terms)
    return waiting


def confirm_upgrade(token: str, terms: Optional[pickup_data.Terms] = None) -> int:
    """admin 確認這些照片的來源與期限，原本的取件碼照舊使用。一台主機只需要一次。

    選擇不限期限時，收件政策也是不限期限，之後和沒有用過限時取件的主機相同；指定期限時，收件政策另外決定。
    """
    global _ledger
    with _lock:
        waiting = check_upgrade(token, terms)
        data = _data.copy()
        data.upgrade = pickup_data.CONFIRMED
        if terms and terms["until"] is None:
            data.intake, data.limited = data.intake or dict(pickup_data.UNLIMITED_POLICY), data.limited or False
        opened = _open(data, waiting, terms)
        if not data.history_gap or _ledger.limited is not data.limited:
            ledger = _ledger.with_limited(data.limited)
            if not data.history_gap:
                ledger = ledger.as_complete()
            try:
                pickup_records.write_ledger(ledger)
                _ledger = ledger
            except (private_dir.PrivateDirError, pickup_records.LedgerFullError) as exc:
                logger.error("✗ 歷史取件碼紀錄無法更新，重新啟動後會再試，之前先發 8 碼：%s", exc)
        return opened


def _open(data: Data, grant_ids: List[str], terms: Optional[pickup_data.Terms] = None) -> int:
    reopened, unknown = _reopened(data, grant_ids), set(_need_terms(data, grant_ids))
    for grant_id in grant_ids:
        grant = data.grants[grant_id]
        opened: Dict[str, Any] = {"state": pickup_data.ACTIVE, "reason": None}
        if terms and grant_id in unknown:
            data.set_terms(grant_id, terms, **opened)
        else:
            data.change_grant(grant_id, session_id=grant["session_id"] if grant["session_id"] in data.sessions else pickup_data.UNLIMITED, **opened)
    _save_looser(data, grant_ids, reopened)
    return len(grant_ids)


def _reopened(data: Data, grant_ids: Iterable[str]) -> List[Entry]:
    """取件碼曾經因為刪除照片記入歷史的，重新開放時要一起更新；已經永久停用的不能開放。"""
    reopened = []
    waiting = {entry[0] for entry in data.to_record if entry[1] in pickup_records.PERMANENT}
    for grant_id in grant_ids:
        grant = data.grants[grant_id]
        known = _ledger.find(grant["code"])
        if known and known[0] in pickup_records.PERMANENT or _ledger.fingerprint(grant["code"]) in waiting \
                or pickup_records.find_elsewhere(data.other_records, grant["code"]):
            raise ChangedError("有取件碼在歷史紀錄裡已經停用，沒有開放任何取件。請重新啟動服務，讓系統重新核對")
        if known and known[0] == pickup_records.DELETED:
            reopened.append(_ledger.entry(grant["code"], pickup_records.REOPENED, grant["photo_id"], data.photos[grant["photo_id"]]["sha256"]))
    return reopened


def intake_version(data: Optional[Data] = None) -> str:
    """代表目前的收件方式；切換或場次有任何改變時就不同。"""
    data = data or _data
    session_id = (data.intake or {}).get("session_id", "")
    return _token([(session_id, data.sessions.get(session_id, {"version": 0})["version"])])


def check_intake(seen: str) -> None:
    _require_available()
    if (_data.intake or {}).get("session_id") == pickup_data.UNLIMITED:
        raise ChangedError("收件方式目前就是不限期限，不需要重新指定。請重新整理頁面")
    if seen != intake_version():
        raise ChangedError("收件方式已經和畫面上不同，沒有做任何變更。請重新整理後再試一次")


def set_unlimited_intake(seen: str) -> None:
    """admin 把收件方式改為不限期限。已經收到的照片不變：限時場次的照片維持原本的期限，暫停的不會跟著開放。"""
    with _lock:
        check_intake(seen)
        data = _data.copy()
        data.intake = dict(pickup_data.UNLIMITED_POLICY)
        _save_looser(data, [], [], keep_terms=True)


def _revision(info: Tuple[Optional[int], ...]) -> str:
    return "-".join(map(str, info))


def revision(filename: str) -> str:
    """等待確認的是哪一個檔案內容：背景檢查時看到的那一個，舊縮圖也在那時清掉。之後又被換掉時要重新看過。"""
    photo_id = _data.by_file.get(filename)
    change = _data.photos[photo_id].get("changed") if photo_id else None
    return _revision((change["size"], change["mtime_ns"], change.get("changed_ns"))) if change else ""


def check_changed(filename: str, seen: str) -> str:
    """等待確認的照片的 photo_id。"""
    _require_available()
    photo_id = _data.by_file.get(filename)
    info = _file_info(filename)
    if photo_id is None or not seen or revision(filename) != seen or not info or _revision(info) != seen:
        raise ChangedError("這張照片的檔案或狀態已經改變，沒有做任何變更。請重新整理後再確認一次")
    return photo_id


def _hash_seen(filename: str, seen: str) -> Hashed:
    hashed = _hash_file(config.INCOMING_DIR / filename)
    if hashed is None or _revision(hashed[1]) != seen:
        raise ChangedError("這張照片剛剛又被換掉，沒有做任何變更。請重新整理後再確認一次")
    return hashed


def replace_changed_photo(filename: str, seen: str, new_code: Callable[[Data], str]) -> None:
    """確認是另一張照片：結束原本的授權，以新的識別碼與取件碼重新收件。分兩次保存，中斷時照片暫時沒有取件碼。"""
    with _lock:
        photo_id = check_changed(filename, seen)
        # 換掉的檔案什麼時候送達、當時是哪一個場次都不能確認：用過期限的主機先暫停，由 admin 指定場次或期限
        arrived = None if _data.limited is False else Arrival("", False, _data.photos[photo_id]["changed"]["at"])
        confirmed = _hash_seen(filename, seen)
        thumbnails.delete_photo_thumbs(filename)
        end([filename], REPLACED)
        issue([filename], new_code, confirmed=confirmed, arrived=arrived)


def keep_changed_photo(filename: str, seen: str) -> None:
    """確認是原照片的後製修正版：沿用原本的識別碼、取件碼與期限；原本就暫停、撤銷或過期的不變。"""
    with _lock:
        photo_id = check_changed(filename, seen)
        hashed = _hash_seen(filename, seen)
        thumbnails.delete_photo_thumbs(filename)
        data, before = _data.copy(), _data.photos[photo_id]
        data.change_photo(photo_id, sha256=hashed[0], **pickup_data.file_fields(hashed[1]), changed=None)
        data.change_grant(data.grant_of[photo_id])  # 版本前進：之前看到的「開放取件」要重新看過這個內容
        _save_looser(data, [data.grant_of[photo_id]], [], {photo_id: before})


# ── 狀態 ───────────────────────────────────────────────────

def photo_state(filename: str) -> Dict[str, Any]:
    """後台照片卡片用的取件碼與狀態。開放這一張時帶回 pickup_token，停用與補發時帶回 pickup_version。沒有授權紀錄時都是空的。"""
    return _state_of(_data, filename)


def _state_of(data: Data, filename: str) -> Dict[str, Any]:
    known = data.current(filename)
    if known is None:
        return {"code": None, "pickup": None, "pickup_token": None, "pickup_version": None, "pickup_revoked": False,
                "pickup_until": None, "pickup_session": None, "pickup_session_name": None, "pickup_own_limit": False, "pickup_needs_terms": False, "pickup_late": False,
                "received_at": None}
    photo_id, grant_id = known
    clock = pickup_clock.read()
    state = data.refusal(grant_id, clock) or pickup_data.ACTIVE
    changed, grant = bool(data.photos[photo_id].get("changed")), data.grants[grant_id]
    openable = not changed and _can_open(data, grant, clock.now)
    version = _open_token(data, [grant_id])
    return {"code": grant["code"], "pickup": "changed" if changed else state, "pickup_token": version if openable else None,
            "pickup_version": version, "pickup_revoked": grant["state"] == pickup_data.REVOKED,
            "pickup_until": None if data.needs_terms(grant) else data.deadline(grant), "pickup_session": grant["session_id"] if grant["session_id"] in data.sessions else None,
            "pickup_session_name": data.sessions.get(grant["session_id"], {}).get("name"),
            "pickup_own_limit": grant["until"] is not None, "pickup_needs_terms": _reissue_needs_terms(data, grant),
            "pickup_late": grant["reason"] == pickup_data.LATE and grant["state"] != pickup_data.REVOKED,
            "received_at": data.photos[photo_id].get("received_at")}


def status() -> Dict[str, Any]:
    """後台總覽與取件確認用；不含取件碼與識別碼。"""
    data, ledger = _data, _ledger
    openable, waiting = _by_source(data)
    changed = [photo for photo in data.photos.values() if photo.get("changed")]
    held = [grant for grant in data.grants.values() if grant["state"] == pickup_data.HELD]
    # 已經逐張開放完，也另外指定了收件政策：沒有要確認的了
    upgrade = data.upgrade == pickup_data.PENDING and (data.intake is None or data.awaiting_upgrade())
    return {
        "problem": _problem,
        "unsaved": _unsaved,
        "unconfirmed": _unsaved and _unconfirmed,
        "intake": "unknown" if "session_id" not in (data.intake or {}) else data.intake["session_id"],
        "intake_name": data.sessions.get((data.intake or {}).get("session_id"), {}).get("name"),
        "intake_version": intake_version(data),
        "clock": pickup_clock.doubt(),
        "clock_unsaved": pickup_clock.unsaved(),
        "needs_terms": len(_need_terms(data, openable.values())),
        "late": sum(1 for grant in held if grant["reason"] in (pickup_data.LATE, pickup_data.SESSION_REVOKED)),
        "held": len(held),
        "openable": len(openable),
        "upgrade": {"count": len(waiting), "token": _open_token(data, waiting.values())} if upgrade else None,
        "change_time": _change_time,
        "open_token": _open_token(data, openable.values()),
        "without_code": sum(1 for grant in held if not grant["code"]),
        "reasons": dict(Counter(grant["reason"] for grant in held)),
        "held_files": list(openable)[:config.PICKUP_STATUS_LIST_LIMIT],
        "without_reissue": sum(1 for grant_id in data.grant_of.values() if data.grants[grant_id]["state"] == pickup_data.REVOKED
                               and data.grants[grant_id]["reason"] == pickup_data.REISSUED),
        "interrupted": sum(1 for grant_id in data.grant_of.values() if data.grants[grant_id]["reason"] == pickup_data.INTERRUPTED),
        "changed": len(changed),
        "changed_files": [
            {"filename": photo["file"], "at": photo["changed"]["at"], "verified": photo["sha256"] is not None,
             "revision": revision(photo["file"]), "state": data.grants[data.grant_of[data.by_file[photo["file"]]]]["state"]}
            for photo in changed[:config.PICKUP_STATUS_LIST_LIMIT]
        ],
        "unhashed": sum(1 for photo in data.photos.values() if photo["sha256"] is None),
        "history_complete": history_complete(),
        "history_ratio": round(ledger.used_ratio(), 3),
        "history_count": ledger.count(),
        "history_full": ledger.full(),
        "history_warning": ledger.used_ratio() >= config.PICKUP_LEDGER_WARN_RATIO,
    }


# ── 載入 ───────────────────────────────────────────────────

def _accounts_used() -> bool:
    try:
        return any(account.get("user_id") for account in auth.parse_accounts(config.ACCOUNTS_FILE.read_bytes()))
    except FileNotFoundError:
        return False
    except (OSError, auth.AccountsUnavailableError):
        return True  # 無法判斷時不當成新主機


def before_private_dir() -> None:
    """服務啟動、建立受保護資料夾之前呼叫：帳號用過了資料夾卻不在，代表它遺失，不是第一次升級。"""
    global _private_dir_lost
    _private_dir_lost = not private_dir.exists() and _accounts_used()


def check_change_time() -> None:
    """服務啟動時檢查一次並記錄；取件時不再檢查，也不重複寫日誌。"""
    global _change_time
    _change_time = file_times.works_in(config.INCOMING_DIR)
    if _change_time is False:
        logger.warning("⚠ 照片資料夾所在的磁碟沒有可靠的檔案改變時間：同大小、同修改時間的替換看不出來。正式主機請使用 NTFS、ext4 或 XFS")
    elif _change_time is None:
        logger.warning("⚠ 無法檢查照片資料夾的檔案改變時間，請確認資料夾可以寫入")


def _private_dir_replaced() -> bool:
    """資料夾曾經遺失又重新建立：帳號的驗證器金鑰是用另一把主金鑰加密的。"""
    try:
        accounts = auth.parse_accounts(config.ACCOUNTS_FILE.read_bytes())
        key_id = json.loads(private_dir.read_file(config.MFA_KEY_FILE_NAME, "MFA 主金鑰") or b"{}").get("key_id")
    except (OSError, ValueError, auth.AccountsUnavailableError, private_dir.PrivateDirError):
        return False
    used: Set[Any] = {account["mfa"]["secret"].get("key_id") for account in accounts if account.get("mfa")}
    return bool(used) and key_id not in used


def _read_access(path: Path) -> Tuple[str, Optional[Data]]:
    decoded: List[Data] = []

    def valid(raw: Any) -> bool:
        try:
            decoded.append(Data.decode(raw))
            return True
        except (KeyError, TypeError, ValueError, AttributeError):
            return False

    if persistence.read_json(path, valid, pickup_data.intact) is None:
        return (pickup_recovery.DAMAGED if path.exists() else pickup_recovery.MISSING), None
    return pickup_recovery.OK, decoded[0]


def valid_codes(codes: Any) -> bool:
    return (
        isinstance(codes, dict) and all(isinstance(name, str) and isinstance(code, str) for name, code in codes.items())
        and len(set(codes.values())) == len(codes)
    )


def _read_codes(path: Path) -> Tuple[str, Dict[str, str]]:
    try:
        codes = persistence.read_json(path, valid_codes)
    except OSError as exc:
        logger.error("取件碼資料無法讀取: %s", exc)
        return pickup_recovery.DAMAGED, {}
    if codes is None:
        return (pickup_recovery.DAMAGED if path.exists() else pickup_recovery.MISSING), {}
    return pickup_recovery.OK, codes


def _codes_marked(path: Path) -> bool:
    try:
        return path.read_bytes().endswith(config.PICKUP_CODES_MARK.encode())
    except FileNotFoundError:
        return False


def _read_record(read: Callable[[], Any]) -> Tuple[str, Any]:
    try:
        value = read() if private_dir.exists() else None
    except pickup_records.DamagedError as exc:
        logger.error("✗ %s", exc)
        return pickup_recovery.DAMAGED, None
    return (pickup_recovery.MISSING if value is None else pickup_recovery.OK), value


def _has_photos(folder: Path) -> bool:
    try:
        with os.scandir(folder) as found:
            return any(Path(entry.name).suffix.lower() in config.SUPPORTED_IMAGE_FORMATS for entry in found)
    except FileNotFoundError:
        return False


def read_files(access_file: Path, codes_file: Path) -> pickup_recovery.Files:
    """只讀取，不修改。讀不到（權限、磁碟、較新的格式）時拋出例外，不當成遺失。"""
    access, ledger = _read_access(access_file), _read_record(pickup_records.read_ledger)
    data = access[1]
    if data and data.to_record and data.record_key and ledger[1] and data.record_key != ledger[1].encoded_key():
        # 認不出這些指紋，當成已經補記就會忘記停用過哪些碼
        raise OSError("授權檔裡待補記的停用紀錄屬於另一份歷史紀錄；請放回原本的受保護資料夾")
    return pickup_recovery.Files(
        access, _read_record(pickup_records.read_guard), ledger, _read_codes(codes_file),
        _private_dir_lost or _private_dir_replaced(), _codes_marked(codes_file),
        _has_photos(access_file.parent / config.INCOMING_DIR.name), pickup_clock.used(),
    )


READ_ERRORS = (OSError, private_dir.PrivateDirError, pickup_records.NewerFormatError)


def load() -> Optional[Dict[str, str]]:
    """啟動與還原後載入；回傳 photo_codes.json 目前的內容，不存在、損壞或由舊版寫入時是 None。沒有授權紀錄而取件碼檔案損壞時拋出 CodesDamagedError。"""
    global _data, _guard, _ledger, _unrecorded, _problem, _unsaved, _unconfirmed
    with _lock:
        try:
            files = read_files(config.PICKUP_ACCESS_FILE, config.PHOTO_CODES_FILE)
        except READ_ERRORS as exc:
            _problem, _data = str(getattr(exc, "strerror", None) or exc), Data()
            logger.critical("✗ 取件授權資料讀不到，全部暫停取件；照片照常收件與保存。修正後請重新啟動服務：%s", _problem)
            return None
        result = pickup_recovery.resolve(files, _file_info)
        try:
            pickup_clock.load(result.data.limited is True, _last_change(result.data))
            pickup_arrivals.load()
        except READ_ERRORS as exc:
            _problem, _data = str(getattr(exc, "strerror", None) or exc), Data()
            logger.critical("✗ 取件期限的時間紀錄讀不到，全部暫停取件；照片照常收件與保存。修正後請重新啟動服務：%s", _problem)
            return None
        _problem, _unsaved, _unconfirmed, _unrecorded = None, False, False, []
        _data, _guard, _ledger = result.data, files.guard[1], result.ledger
        _data.to_record = list(result.entries)  # 寫入歷史紀錄之前任何一步失敗，都還留著
        for note in result.notes:
            logger.warning("⚠ %s", note)
        if _data.upgrade == pickup_data.PENDING:
            logger.warning("⚠ 既有照片的取件等待 admin 確認一次：第一次升級，或授權紀錄遺失。請在後台「照片」頁處理；照片照常收件與保存")
        try:
            _save_resolved(files, result)
        except (OSError, private_dir.PrivateDirError) as exc:
            _unsaved = True
            logger.error("✗ 取件授權無法保存，稍後會再試：%s", exc)
        return files.codes[1] if files.codes[0] == pickup_recovery.OK and files.codes_marked else None


def _last_change(data: Data) -> float:
    """授權資料裡由這台主機記下的最晚時間；照片檔名與修改時間可能來自相機，不採用。"""
    times = [grant.get(name) for grant in data.grants.values() for name in ("issued_at", "revoked_at")]
    times += [session.get("created_at") for session in data.sessions.values()]
    return max((at for at in times if at), default=0)


def _save_resolved(files: pickup_recovery.Files, result: pickup_recovery.Result) -> None:
    """寫入順序和一般變更相同：越會收緊的越先寫，確認紀錄最後。每一步中斷，下次啟動重做的結果都一樣。"""
    data = result.data
    guard_state = _guard.state if _guard else None
    empty = not data.photos and data.upgrade is None and files.access[0] == pickup_recovery.MISSING and (result.first or guard_state == pickup_records.EMPTY)
    if result.first and not empty:
        _write_guard(data, pickup_records.MIGRATING)
    recording = bool(result.entries or data.other_records)
    if recording:
        entries, data.to_record = data.to_record, []
        _record_history(data, entries)
    elif result.ledger is not files.ledger[1]:
        pickup_records.write_ledger(result.ledger)
    if empty:
        _write_guard(data, pickup_records.EMPTY)  # 還沒有照片：不必建立授權檔
        return
    if result.first or result.notes or recording or files.access[0] != pickup_recovery.OK or data.limited is not files.access[1].limited:
        _write_access(data)
    _write_guard(data)


# ── 還原備份 ─────────────────────────────────────────────────

def _current_for_restore(storage_dir: Path) -> Tuple[Optional[pickup_recovery.Result], Ledger]:
    """目前主機的授權與歷史紀錄；授權還沒有用過時是 None，備份裡的授權就全部暫停。

    讀不到時不能當成沒有：已停用的紀錄可能只在授權檔裡，還原會把它換掉。拋出 OSError，保留目前的資料。
    """
    try:
        files = read_files(storage_dir / config.PICKUP_ACCESS_FILE.name, storage_dir / config.PHOTO_CODES_FILE.name)
        result = pickup_recovery.resolve(files, functools.partial(_file_info, folder=storage_dir / config.INCOMING_DIR.name))
    except READ_ERRORS as exc:
        raise OSError(f"目前主機的取件授權讀不到，沒有還原：{getattr(exc, 'strerror', None) or exc}。請先排除讀取的問題再還原") from exc
    except pickup_recovery.CodesDamagedError as exc:  # 沒有授權檔；歷史紀錄在受保護資料夾，還原後照樣核對
        logger.warning("⚠ 目前主機的取件碼檔案已損壞，還原後全部先暫停：%s", exc)
        return None, files.ledger[1] or Ledger.new(complete=False)
    if not result.first:
        return result, result.ledger
    return None, result.ledger


def _verified_hashes(folder: Path, current: Optional[pickup_recovery.Result], sizes: Dict[str, int]) -> Dict[str, str]:
    """目前主機上仍然存在、沒有被換掉的照片 → 內容雜湊；只有這些才能證明和備份裡的是同一張。"""
    hashes: Dict[str, str] = {}
    for photo in current.data.photos.values() if current else ():
        path = folder / photo["file"]
        if photo["size"] != sizes.get(photo["file"]):
            continue
        try:
            digest = photo["sha256"] or (_hash_file(path) or [None])[0]
            if digest and _unchanged(photo, _stat(path)):
                hashes[photo["file"]] = digest
        except OSError:
            continue
    return hashes


def prepare_restore(storage_dir: Path, restored_dir: Path, manifest: Dict[str, Any]) -> Callable[[], List[str]]:
    """還原時合併取件授權。這裡先做需要較久的內容比對，回傳的函式在替換資料之前（持有帳號鎖）寫入 restored_dir，並回傳給管理員的說明。

    後台與指令列還原都走這裡。結果和備份資料一起替換，不會只換到一半；受保護資料夾的紀錄在下次載入時跟上。
    """
    incoming = config.INCOMING_DIR.name
    photos = {path.name: (record["size"], record["sha256"]) for name, record in manifest.items()
              if (path := PurePosixPath(name)).parent.as_posix() == incoming}
    try:
        backup = _read_access(restored_dir / config.PICKUP_ACCESS_FILE.name)[1]
    except pickup_records.NewerFormatError as exc:
        raise ValueError(f"備份裡的{exc}，沒有還原") from exc
    codes = _read_codes(restored_dir / config.PHOTO_CODES_FILE.name)[1]
    current, ledger = _current_for_restore(storage_dir)
    images = {name for name in photos if Path(name).suffix.lower() in config.SUPPORTED_IMAGE_FORMATS}
    if current is None and backup is None and not codes and not images:
        return lambda: gallery_restore.merge(storage_dir, restored_dir, set(), set())  # 兩邊都沒有取件資料
    hashes = _verified_hashes(storage_dir / incoming, current, {name: size for name, (size, _) in photos.items()})

    def write() -> List[str]:
        same = {name for name, digest in hashes.items() if name in images and digest == photos[name][1]}
        notices = gallery_restore.merge(storage_dir, restored_dir, images, same)
        merged = pickup_recovery.merge(current, backup, codes, photos, hashes, ledger)
        for photo_id, photo in merged.photos.items():  # 解壓縮的檔案已經核對過雜湊；之後再被換掉就看得出來
            info = _file_info(photo["file"], restored_dir / incoming)
            times = {name: value for name, value in pickup_data.file_fields(info).items() if name != "size"}
            changes = {"changed": {**photo["changed"], **times}} if photo.get("changed") else times
            merged.change_photo(photo_id, **changes)
        persistence.atomic_write_text(restored_dir / config.PICKUP_ACCESS_FILE.name, merged.encode())
        persistence.atomic_write_json(restored_dir / config.PHOTO_CODES_FILE.name, dict(merged.usable()), indent=None,
                                      end=config.PICKUP_CODES_MARK)
        held = sum(1 for grant in merged.grants.values() if grant["state"] == pickup_data.HELD)
        if held:
            logger.warning("⚠ 還原後有 %d 張照片的取件先暫停，請由 admin 在後台「照片」頁確認後開放", held)
            notices.append(f"取件：{held} 張照片無法確認授權是否仍然有效，已先暫停。請由 admin 在「照片」頁確認後開放")
        if merged.history_gap or not ledger.complete:
            notices.append("取件：歷史取件碼紀錄不完整。備份之後在其他主機停用或刪除過的取件碼，這台主機無從得知；開放取件之前請先核對")
        return notices

    return write


# ── 退回舊版之前（服務已停止）──────────────────────────────────

def downgrade_preview() -> Dict[str, int]:
    """目前的照片與授權數量，以及退版準備會影響多少；只讀取，不改變任何檔案。讀不到或還沒有建立授權時拋出 OSError。"""
    try:
        files = read_files(config.PICKUP_ACCESS_FILE, config.PHOTO_CODES_FILE)
        result = pickup_recovery.resolve(files, _file_info)
    except (*READ_ERRORS, pickup_recovery.CodesDamagedError) as exc:
        raise OSError(f"取件授權資料讀不到：{getattr(exc, 'strerror', None) or exc}") from exc
    if result.first:
        raise OSError("這份資料還沒有建立取件授權。從來沒有升級過就不需要退版準備；升級到一半的，請先用目前版本啟動一次服務")
    data = result.data
    pickup_clock.load(data.limited is True, _last_change(data))
    clock = pickup_clock.read()
    usable = (None, pickup_data.CLOCK)  # 主機時間異常只是暫時拒絕，退版準備一樣要暫停
    states = Counter(pickup_data.ACTIVE if (refusal := data.refusal(grant_id, clock)) in usable else refusal for grant_id in data.grant_of.values())
    return {
        "photos": len(data.photos), "grants": len(data.grants), **{state: states[state] for state in (
            pickup_data.ACTIVE, pickup_data.HELD, pickup_data.REVOKED, pickup_data.EXPIRED)},
        "limited": sum(1 for grant_id in data.grant_of.values()
                       if data.refusal(grant_id, clock) in usable and data.deadline(data.grants[grant_id]) is not None),
        "missing": sum(1 for photo in data.photos.values() if _file_info(photo["file"]) is None),
    }


def prepare_downgrade() -> int:
    """全部有效的取件先暫停，並清空 photo_codes.json：舊版不認識停用與期限，只看那一個檔案。回傳暫停的張數。

    授權、取件碼與歷史紀錄都留在授權檔與受保護資料夾，回到新版後由 admin 開放。重複執行的結果相同。
    """
    with _lock:
        try:
            load()
        except pickup_recovery.CodesDamagedError as exc:
            raise OSError(str(exc)) from exc
        if _problem is not None or _unsaved:
            raise OSError(f"取件授權資料無法使用：{_problem or '無法寫入'}")
        check_expiry()
        data, clock = _data.copy(), pickup_clock.read()
        active = [grant_id for grant_id in data.grant_of.values() if data.refusal(grant_id, clock) in (None, pickup_data.CLOCK)]
        for grant_id in active:
            data.hold(grant_id, pickup_data.PREPARED)
        if active:
            _save_tighter(data, [], [])
        # 等待確認第一次升級的取件碼平常會留在裡面；這裡一起移除，舊版才不會繼續讓它們取件
        persistence.atomic_write_json(config.PHOTO_CODES_FILE, {}, indent=None, end=config.PICKUP_CODES_MARK)
        persistence.sync_dir(config.PHOTO_CODES_FILE.parent)  # 沒有同步時，斷電後可能又看到原本的內容
        return len(active)


# ── 清除上一場活動 ───────────────────────────────────────────

def forget_everything() -> None:
    """清除上一場活動（服務已停止）：依目前的檔案把取件碼記入歷史，並註明之後沒有授權檔是正常的。"""
    if not private_dir.exists():
        return
    records = (config.PICKUP_GUARD_FILE_NAME, config.PICKUP_LEDGER_FILE_NAME)
    if not config.PICKUP_ACCESS_FILE.exists() and not any((private_dir.path() / name).exists() for name in records):
        return  # 還沒有用過取件授權
    try:
        load()
    except pickup_recovery.CodesDamagedError as exc:
        raise OSError(str(exc)) from exc
    clear()
