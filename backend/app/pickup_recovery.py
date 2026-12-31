"""啟動、還原與異常時，由手上的檔案決定每一筆取件授權的狀態。只計算，不寫檔。

原則：不能證明是最新、是同一張照片的授權就暫停，等 admin 確認；任何檔案遺失、損壞或版本不一致都不會放寬。
同樣的檔案重複計算，結果相同，所以寫到一半中斷時，下次啟動重做一次即可。

各檔案的權威性與寫入順序見 docs/configuration.md「取件授權的檔案」。
"""

import re
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from app import config, pickup_clock, pickup_data, pickup_records
from app.pickup_data import Data
from app.pickup_records import Entry, Guard, Ledger

OK, MISSING, DAMAGED = "ok", "missing", "damaged"

# 沒有可用的授權檔時，手上的資料從哪裡來
NEW_HOST = "new-host"  # 沒有照片也沒有任何紀錄
UNPROVEN = "unproven"  # 有既有照片，沒有任何授權紀錄：第一次升級與資料全部遺失看起來相同，由 admin 確認
USED = "used"          # 能證明用過取件授權：資料遺失、損壞或版本不一致，或一切正常

FileInfo = Callable[[str], pickup_data.FileInfo]  # 檔名 → 檔案目前的資訊；不存在時 None


class CodesDamagedError(RuntimeError):
    """沒有授權紀錄時 photo_codes.json 不能讀取：它是唯一的依據，不可當成沒有取件碼。"""


class Files(NamedTuple):
    """讀到的檔案。讀取失敗（權限、磁碟）不會走到這裡，由 pickup_access 停止取件。"""
    access: Tuple[str, Optional[Data]]
    guard: Tuple[str, Optional[Guard]]
    ledger: Tuple[str, Optional[Ledger]]
    codes: Tuple[str, Dict[str, str]]
    private_dir_lost: bool = False
    codes_marked: bool = False  # photo_codes.json 結尾有新版的記號。只是輔助：有就證明用過，沒有不代表沒用過
    has_photos: bool = False    # 照片資料夾裡有照片
    clock_used: bool = False    # 有取件期限的時間紀錄：用過限時取件


class Result(NamedTuple):
    data: Data
    ledger: Ledger
    entries: List[Entry]  # 要加入歷史碼紀錄的碼
    first: bool           # 第一次建立授權紀錄：先寫「遷移中」
    notes: List[str]


class Arrival(NamedTuple):
    """照片到達當時的情況。"""
    session_id: str  # 無法確認時是空字串
    late: bool       # 到達時已經確定超過期限：處理期間延長了場次，也不會自動開放
    at: int          # 到達的時間


def intake_terms(data: Data, arrived: Optional[Arrival] = None) -> Dict[str, Any]:
    """收到的照片要用的授權條件。arrived 是照片到達當時的 pickup_access.arrival()，None 代表現在。無法確認政策、場次已停用或確定超過期限時，照片照收，取件先暫停。

    期限只看場次。主機時間異常、還不能確定有沒有過期時照常歸入場次，能不能取件由 Data.refusal() 決定。
    """
    session_id = (data.intake or {}).get("session_id") if arrived is None else arrived.session_id
    if session_id not in data.sessions:
        reason = pickup_data.UPGRADE if data.upgrade == pickup_data.PENDING else pickup_data.INTAKE_UNKNOWN
        return {"session_id": None, "state": pickup_data.HELD, "reason": reason}
    session = data.sessions[session_id]
    if session.get("revoked"):
        return {"session_id": session_id, "state": pickup_data.HELD, "reason": pickup_data.SESSION_REVOKED}
    if arrived and arrived.late or session.get("expired") or pickup_data.refuse_by_time(session["until"], pickup_clock.read()) == pickup_data.EXPIRED:
        return {"session_id": session_id, "state": pickup_data.HELD, "reason": pickup_data.LATE}
    return {"session_id": session_id}


def _limited(files: Files) -> Optional[bool]:
    """這份資料有沒有用過限時取件（Data.limited）。任何一份紀錄說有就算有；受保護資料夾的紀錄都不在時，沒有證據不代表沒有。"""
    known = [record.limited for _, record in (files.access, files.guard, files.ledger) if record is not None]
    if files.clock_used or True in known:
        return True
    if None in known or files.guard[1] is None and files.ledger[1] is None:
        return None
    return False


def received_at(name: str, info: pickup_data.FileInfo) -> Optional[int]:
    """系統收到照片的時間：檔名開頭的毫秒時間戳；沒有改名的相機檔案用修改時間。"""
    if re.match(config.INCOMING_NAME_PATTERN, name):
        return int(name[:13]) // 1000
    return info[1] // 1_000_000_000 if info else None


def _add(data: Data, name: str, code: Optional[str], info: pickup_data.FileInfo, **terms: Any) -> None:
    data.add(pickup_data.new_photo(name, info, None, received_at(name, info)),
             pickup_data.new_grant(pickup_data.new_id(), code, **terms))


def _source(files: Files) -> str:
    """缺少紀錄只能說明「沒有證據」，不能證明是第一次升級；所以只有完全沒有資料的主機不必確認。"""
    guard_state, guard = files.guard
    access_state, data = files.access
    if files.codes_marked or files.clock_used:
        return USED
    if guard is not None and guard.state == pickup_records.MIGRATING:  # 上次建立到一半
        return UNPROVEN if data is None or data.store_id != guard.store_id else USED
    if (guard_state, access_state, files.ledger[0]) != (MISSING, MISSING, MISSING) or files.private_dir_lost:
        return USED
    return UNPROVEN if files.codes[0] == DAMAGED or files.codes[1] or files.has_photos else NEW_HOST


def _start(files: Files, file_info: FileInfo, source: str) -> Result:
    """還沒有授權紀錄。既有照片保留取件碼、先暫停，等 admin 確認一次；收件政策也可能是遺失的，一起等確認。"""
    if files.codes[0] == DAMAGED:
        raise CodesDamagedError("取件碼資料無法讀取，請先從備份復原")
    if source == NEW_HOST:
        return Result(Data(None, dict(pickup_data.UNLIMITED_POLICY)), Ledger.new(complete=True), [], True, [])
    guard = files.guard[1]
    data = Data(guard.store_id if guard else None, None)
    data.upgrade, data.limited = pickup_data.PENDING, None  # 之後收到的照片也一起等確認，見 intake_terms()
    for name, code in files.codes[1].items():
        _add(data, name, code, file_info(name), session_id=None, state=pickup_data.HELD, reason=pickup_data.UPGRADE)
    return Result(data, (files.ledger[1] or Ledger.new(complete=False)).with_limited(None), [], True,
                  [f"找到 {len(data.photos)} 個既有的取件碼，但沒有授權紀錄：取件碼都保留，先暫停取件"])


def _rebuild(files: Files, ledger: Ledger, file_info: FileInfo) -> Result:
    """授權檔不見了：photo_codes.json 沒有期限與撤銷資訊，所以只用來找回取件碼，全部先暫停。"""
    guard = files.guard[1]
    data = Data(guard.store_id if guard else None, guard.intake if guard else None)
    data.restrictions, data.openings = (guard.restrictions + 1, guard.openings) if guard else (1, 0)
    data.hold_unrecorded = pickup_data.DATA_LOST
    entries = []
    for name, code in files.codes[1].items():
        info, known = file_info(name), ledger.find(code)
        reason = known[0] if known else None
        if info is None:
            if known is None:
                entries.append(ledger.entry(code, pickup_records.DELETED))
        elif reason in (pickup_records.ENDED, pickup_records.REFUSED):
            _add(data, name, None, info, session_id=None, state=pickup_data.REVOKED, reason=pickup_data.HISTORY)
        else:  # 已刪除過的碼：不能確認是不是同一張照片
            _add(data, name, None if reason == pickup_records.DELETED else code, info,
                 session_id=None, state=pickup_data.HELD, reason=pickup_data.DATA_LOST)
    return Result(data, ledger, entries, False, [f"取件授權資料遺失或損壞，已重建並暫停 {len(data.photos)} 張照片的取件"])


def _check_freshness(data: Data, guard: Optional[Guard]) -> Optional[str]:
    """授權檔不能證明是最新時暫停全部；回傳說明。"""
    if guard is None:
        data.refuse_upgrade(pickup_data.GUARD_LOST)
        data.hold_all(pickup_data.GUARD_LOST)
        if data.hold_unrecorded != pickup_data.RESTORED:  # 剛由備份還原到沒有紀錄的主機：merge() 已經決定哪些期限可以保留
            data.doubt_limits()
        data.hold_unrecorded = pickup_data.GUARD_LOST
        data.intake = None
        data.restrictions += 1
        return "取件授權的確認紀錄不見了，無法確認授權是不是最新，已暫停既有照片的取件"
    if data.store_id != guard.store_id or data.restrictions < guard.restrictions or data.openings < guard.openings:
        data.refuse_upgrade(pickup_data.STALE)
        data.hold_all(pickup_data.STALE)
        data.doubt_limits()
        data.hold_unrecorded = pickup_data.STALE  # 副本裡沒有的照片，之後可能被暫停過
        _keep_earlier_limit(data, guard.intake)
        data.intake = None if data.store_id != guard.store_id else guard.intake
        data.store_id, data.restrictions = guard.store_id, max(data.restrictions, guard.restrictions) + 1
        return "取件授權資料是舊的副本，或屬於另一份資料，已暫停既有照片的取件"
    if data.openings > guard.openings and data.undo_terms and not data.opening and data.upgrade != pickup_data.CONFIRMED:  # 延長、移動或建立場次沒有完成：全部回到原本的期限，原本有效的照常取件
        data.restore_terms()
        data.opening, data.undo, data.undo_terms = [], {}, {}
        data.restrictions += 1
        return "上次變更取件期限沒有完成，已回到變更之前的期限"
    if data.openings > guard.openings:
        interrupted = pickup_data.UNCONFIRMED
        if data.upgrade == pickup_data.CONFIRMED:  # 確認第一次升級沒有完成：回到等待確認
            data.upgrade, interrupted = pickup_data.PENDING, pickup_data.UPGRADE
        for grant_id in data.opening:
            if grant_id not in data.grants:
                continue
            photo_id = data.grants[grant_id]["photo_id"]
            if photo_id in data.undo:  # 確認修正版沒有完成：回到等待逐張確認，不可變成「全部開放」會放行的暫停
                data.photos[photo_id] = data.undo[photo_id]
            else:
                data.hold(grant_id, interrupted)
        data.restore_limits()
        data.opening, data.undo, data.undo_terms = [], {}, {}
        data.restrictions += 1
        data.intake = data.intake if _same_intake(data.intake, guard.intake) else None
        return "上次開放取件沒有完成，已維持暫停"
    if not _same_intake(data.intake, guard.intake):
        data.intake = None
        data.restrictions += 1
        return "收件政策的兩份紀錄不一致，新照片的取件先暫停"
    if _keep_earlier_limit(data, guard.intake):
        data.restrictions += 1
        return "場次期限的兩份紀錄不一致，已採用較早的期限"
    return None


def _same_intake(first: pickup_records.Policy, second: pickup_records.Policy) -> bool:
    """縮短或到期寫到一半時，確認紀錄裡的期限副本會落後，場次還是同一個：以授權檔的場次為準。"""
    return (first and first["session_id"]) == (second and second["session_id"])


def _keep_earlier_limit(data: Data, intake: pickup_records.Policy) -> bool:
    """舊副本裡的場次可能是縮短之前的，內容也可能損壞：確認紀錄記得的期限比較早時採用它。"""
    session = data.sessions.get(intake["session_id"]) if intake else None
    if session and intake["until"] is not None and session["until"] is not None and intake["until"] < session["until"]:
        data.set_session(intake["session_id"], until=intake["until"])
        return True
    return False


def _apply_ended(data: Data, guard: Guard, ledger: Ledger, newer: bool) -> bool:
    """確認紀錄記得已經停用或過期的場次，授權檔卻沒有：授權檔是之前的副本。

    停用時裡面所有的授權都停用了，包含有自己期限的，停用之後補發的也不會在這份副本裡。停用是永久的；
    過期之後可能又延長過，授權檔比較新（newer）時以它為準。
    """
    changed = False
    for session_id, state in guard.ended.items():
        session = data.sessions.get(session_id)
        if session is None or session.get("revoked") or state == pickup_data.EXPIRED and (newer or session.get("expired")):
            continue
        changed = True
        if state == pickup_data.EXPIRED:
            data.set_session(session_id, expired=True)
            continue
        entries = [ledger.session_entry(session_id)]
        for grant_id, grant in list(data.grants.items()):
            if grant["session_id"] == session_id and grant["state"] != pickup_data.REVOKED:
                if grant["code"]:
                    entries.append(ledger.entry(grant["code"], pickup_records.ENDED, grant["photo_id"], data.photos[grant["photo_id"]]["sha256"]))
                data.revoke(grant_id, pickup_data.HISTORY)
        data.set_session(session_id, revoked=True)
        data.to_record = data.to_record + entries
    return changed


def _apply_history(data: Data, ledger: Ledger, ended: str) -> int:
    """歷史碼紀錄比授權檔先寫入：已經記入的，授權檔還沒跟上時也算數。ended 是停用的原因。"""
    changed = 0
    for session_id in list(data.sessions):
        if session_id != pickup_data.UNLIMITED and not data.session_revoked({"session_id": session_id}) and ledger.session_ended(session_id):
            data.set_session(session_id, revoked=True)
            changed += 1
    for grant_id, grant in list(data.grants.items()):
        if grant["state"] != pickup_data.REVOKED and ledger.grant_ended(grant_id):
            data.revoke(grant_id, ended)
            changed += 1
            continue
        known = ledger.find(grant["code"]) if grant["code"] else None
        if known is None or known[0] == pickup_records.REOPENED:
            continue
        sha256 = data.photos[grant["photo_id"]]["sha256"]
        if known[0] in pickup_records.PERMANENT:
            data.revoke(grant_id, ended)
        elif known[1] == grant["photo_id"] or (sha256 is not None and known[2] == sha256):
            if not data.hold(grant_id, pickup_data.HISTORY):
                continue
        else:  # 這個碼以前屬於另一張照片
            data.hold(grant_id, pickup_data.HISTORY)
            data.change_grant(grant_id, code=None)
        changed += 1
    return changed


def _follow_codes(data: Data, codes: Dict[str, str], ledger: Ledger, file_info: FileInfo) -> List[Entry]:
    """photo_codes.json 裡有授權檔沒有的碼：這段期間執行過舊版程式。

    舊版替既有照片補發的碼不採用。沒有紀錄的照片保留取件碼但先暫停：舊版沒有留下照片內容的紀錄，授權檔退回較早的
    副本時看起來也完全相同，都不能確認取件碼給出去之後照片沒有被換掉。
    """
    entries = []
    for name, code in codes.items():
        if code in data.by_code or ledger.find(code):
            continue
        info = file_info(name)
        if name in data.by_file or info is None:
            entries.append(ledger.entry(code, pickup_records.REFUSED))
            continue
        terms = intake_terms(data)
        if data.limited is not False and terms["session_id"] is not None:
            terms = {"session_id": None}  # 照片什麼時候收到、當時的收件方式與單張期限都不能確認
        data.restrictions += 1  # 同一份舊的授權檔再換回來一次時，也要看得出它是舊的
        _add(data, name, code, info, **{"reason": pickup_data.DOWNGRADE, **terms, "state": pickup_data.HELD})
    return entries


def _with_waiting(ledger: Ledger, data: Data) -> Ledger:
    """判斷時連同還沒補記的一起看。"""
    if data.to_record:
        ledger = ledger.with_entries(data.to_record)
    return ledger.with_others(data.other_records) if data.other_records else ledger


def resolve(files: Files, file_info: FileInfo) -> Result:
    if (source := _source(files)) != USED:
        return _start(files, file_info, source)
    result = _resolve_used(files, file_info)
    if result.ledger.limited is not result.data.limited:  # 授權檔之後遺失時，靠它知道照片可能有期限
        result = result._replace(ledger=result.ledger.with_limited(result.data.limited))
    return result


def _resolve_used(files: Files, file_info: FileInfo) -> Result:
    guard, limited = files.guard[1], _limited(files)
    notes = []
    ledger, data = files.ledger[1], files.access[1]
    if ledger is None:
        ledger = Ledger.from_key(data.record_key) if data and data.to_record and data.record_key else Ledger.new(complete=False)
        notes.append("歷史取件碼紀錄遺失或損壞，已重新建立；不能保證記得所有用過的取件碼")
    elif ledger.complete and (guard is None or ledger.count() < guard.history):
        ledger = ledger.as_incomplete()  # 沒有確認紀錄時無從核對筆數，也可能是較早的副本
        notes.append("歷史取件碼紀錄比上次少或無法核對，不能保證記得所有用過的取件碼")
    if data is None and guard is not None and guard.state == pickup_records.EMPTY:
        data = Data(guard.store_id, guard.intake)  # 照片已由管理員清空
        data.limited = limited
        data.restrictions, data.openings = guard.restrictions, guard.openings
        data.hold_unrecorded = pickup_data.DATA_LOST if files.codes[0] == DAMAGED else None
    elif data is None:
        result = _rebuild(files, ledger, file_info)
        result.data.limited = limited
        return result._replace(notes=notes + result.notes)
    else:
        data = data.copy()
        data.limited = limited
        if data.upgrade and (files.ledger[1] is None or guard and ledger.count() < guard.history):
            data.history_gap = True  # 等待確認期間的紀錄真的遺失過：之後確認了也不能說是完整的
        if data.history_gap and ledger.complete:  # 也寫在歷史紀錄本身，授權檔之後遺失時才看得出來
            ledger = ledger.as_incomplete()
        note = _check_freshness(data, guard)
        if note:
            notes.append(note)
        if guard and _apply_ended(data, guard, ledger, files.access[1].openings > guard.openings):
            data.restrictions += 1
            notes.append("授權檔比確認紀錄舊，已停用或過期的場次維持原狀")
        if data.upgrade == pickup_data.CONFIRMED and limited is None:
            data.limited = files.access[1].limited  # admin 確認時已經明確選擇，歷史紀錄還沒跟上
        if data.upgrade == pickup_data.CONFIRMED and not data.history_gap and not ledger.complete:
            ledger = ledger.as_complete()  # 確認之後沒來得及寫入
        if changed := _apply_history(data, _with_waiting(ledger, data), pickup_data.HISTORY if note else pickup_data.INTERRUPTED):
            data.restrictions += 1
            notes.append(f"{changed} 筆場次或取件授權依歷史碼紀錄停用或暫停")
    if guard is not None:
        data.openings = max(data.openings, guard.openings)
    known = _with_waiting(ledger, data)
    entries, data.to_record = list(data.to_record), []
    before = len(data.photos)
    entries += _follow_codes(data, files.codes[1], known, file_info)
    if len(data.photos) > before:
        notes.append(f"加入 {len(data.photos) - before} 張由舊版程式發出取件碼的照片")
    return Result(data, ledger, entries, False, notes)


# ── 還原備份 ─────────────────────────────────────────────────

class _Backup(NamedTuple):
    """備份裡的一張照片；舊格式的備份沒有識別碼，只有檔名與取件碼。"""
    file: str
    code: Optional[str]
    photo_id: Optional[str] = None
    grant_id: Optional[str] = None
    grant: Optional[Dict[str, Any]] = None
    photo: Optional[Dict[str, Any]] = None


def _backup_photos(data: Optional[Data], codes: Dict[str, str]) -> List[_Backup]:
    if data is None:
        return [_Backup(name, code) for name, code in codes.items()]
    return [
        _Backup(photo["file"], data.grants[data.grant_of[photo_id]]["code"], photo_id, data.grant_of[photo_id],
                data.grants[data.grant_of[photo_id]], photo)
        for photo_id, photo in data.photos.items()
    ]


def merge(current: Optional[Result], backup: Optional[Data], codes: Dict[str, str],
          files: Dict[str, Tuple[int, str]], hashes: Dict[str, str], ledger: Ledger) -> Data:
    """還原後的授權資料：和目前主機確定是同一筆的沿用目前狀態，其餘暫停。

    current 是目前主機的資料，沒有或讀不到時為 None；files 是備份裡照片的 (大小, SHA-256)；
    hashes 是目前主機上仍然存在、沒有被換掉的照片的雜湊，不在裡面的不能證明是同一張。
    ledger 是目前主機的歷史紀錄；還沒有時是空的，它的金鑰和待補記的紀錄一起保存，載入時沿用。
    """
    now = current.data if current else None
    waiting = list(current.entries) if current else []
    others = now.other_records if now else {}
    if backup:  # 備份裡待補記的停用：屬於別份歷史紀錄時換不成這裡的指紋，連同原本的金鑰一起留著
        others = pickup_records.merge_others(others, backup.other_records)
        if known := {entry[0]: list(entry[1:]) for entry in backup.to_record if entry[1] in pickup_records.PERMANENT and backup.record_key}:
            others = pickup_records.merge_others(others, {backup.record_key: known})
    own = ledger.encoded_key()
    waiting += [(fingerprint, *entry) for fingerprint, entry in others.get(own, {}).items()]
    others = {key: entries for key, entries in others.items() if key != own}
    ledger = ledger.with_entries(waiting).with_others(others)  # 還沒能寫進歷史紀錄的也算數
    merged = Data(now.store_id if now else None, now.intake if now else None)
    merged.restrictions, merged.openings = (now.restrictions + 1, now.openings) if now else (1, 0)
    merged.hold_unrecorded = pickup_data.RESTORED  # 備份裡沒有取件碼的照片
    if now:
        merged.sessions = dict(now.sessions)
    # 備份裡沒有授權檔時（舊版製作，或遺失），無從得知照片當時有沒有期限
    known = [now.limited if now else ledger.limited, backup.limited if backup else None if codes or files else False]
    merged.limited = True if True in known else None if None in known else False
    # 另一台主機刪除過的取件碼不在這裡的歷史紀錄；舊格式的備份看不出來自哪一台
    merged.history_gap = now is None or now.history_gap or backup is None or backup.history_gap or backup.store_id != now.store_id
    restored: List[str] = []  # 不能證明和目前主機是同一筆的
    before = [data.ended_grants() for data in (now, backup) if data]  # 補發之前的授權也留著，才知道哪些已經停用
    for item in _backup_photos(backup, codes):
        if item.file not in files:  # 備份裡沒有這張照片的檔案
            continue
        size, sha256 = files[item.file]
        held_by = _current_grant(now, item) if now else None
        # 目前主機曾經退回更早的備份。備份裡的是補發之前的那一筆時，版本不能互相比較，以目前主機補發的為準
        newer = held_by and item.grant and (item.grant_id == held_by or item.grant_id not in now.grants) \
            and item.grant["version"] > now.grants[held_by]["version"]
        # 同一筆授權在備份裡已經停用或過期：版本再小也不能靠目前的狀態恢復。目前是之後補發的另一筆時不受影響
        ended = held_by and item.grant_id == held_by and item.grant and item.grant["state"] in (pickup_data.REVOKED, pickup_data.EXPIRED)
        if held_by and hashes.get(item.file) == sha256 and not newer and not ended:
            photo_id = now.grants[held_by]["photo_id"]
            grant = dict(now.grants[held_by])
            if grant["reason"] == pickup_data.UPGRADE:  # 還原之後已經不是單純的升級，改用一般的開放
                grant["reason"] = pickup_data.RESTORED
            _keep_ended(merged, before, photo_id)
            merged.add({**now.photos[photo_id], "size": size, "sha256": sha256}, grant, held_by)
            continue
        code, state, reason = _restored_terms(item, sha256, now, ledger, held_by)
        if code in merged.by_code:
            code = None
        photo_id = item.photo_id if item.photo_id and item.photo_id not in merged.photos else pickup_data.new_id()
        grant = pickup_data.new_grant(photo_id, code, session_id=None, state=state, reason=reason)
        # 場次在這台主機可能不存在：把期限記在這一筆，之後開放也不會變成不限期限。兩邊都有時用較早的
        limits = [backup.deadline(item.grant)] if item.grant else []
        limits += [now.deadline(now.grants[held_by])] if held_by else []
        grant["until"] = min((limit for limit in limits if limit is not None), default=None)
        if item.grant:
            session = item.grant["session_id"]
            # 找不到場次、也沒有任何期限可以依據時留著場次識別碼：之後才知道期限不明，不會當成不限期限
            grant.update(issued_at=item.grant.get("issued_at"),
                         session_id=session if session in merged.sessions or backup.limit_unknown(item.grant) else None)
        if held_by and grant["session_id"] is None and now.limit_unknown(now.grants[held_by]):
            grant["session_id"] = now.grants[held_by]["session_id"]
        # 版本只會前進，之後才分得出哪一份比較新
        grant["version"] = 1 + max([known["version"] for known in (item.grant, held_by and now.grants[held_by]) if known], default=0)
        if any(known.get("unproven") for known in (item.grant, held_by and now.grants[held_by]) if known):
            grant["unproven"] = True
        photo = pickup_data.new_photo(item.file, (size, None, None), sha256, received_at(item.file, None))
        if item.photo and (item.photo.get("changed") or item.photo["sha256"] not in (None, sha256)
                           or item.photo["size"] not in (None, size)):
            # 備份時檔案已經被換掉，還沒確認是不是同一位客人：仍然要逐張確認
            photo.update(size=item.photo["size"], sha256=item.photo["sha256"],
                         changed={"at": (item.photo.get("changed") or {}).get("at") or int(time.time()), **pickup_data.file_fields((size, None, None)), "sha256": sha256})
        _keep_ended(merged, before, photo_id)
        restored.append(merged.add(photo, grant, item.grant_id if item.grant_id not in merged.grants else None))
    merged.doubt_limits(restored)
    merged.to_record = waiting + _codes_left_behind(now, merged, ledger, backup)
    merged.record_key, merged.other_records = own, others
    return merged


def _keep_ended(merged: Data, before: List[Dict[str, Dict[str, Dict[str, Any]]]], photo_id: str) -> None:
    for known in before:
        for grant_id, grant in known.get(photo_id, {}).items():
            merged.grants.setdefault(grant_id, grant)


def _current_grant(now: Data, item: _Backup) -> Optional[str]:
    """目前主機上同一個檔名、識別碼或取件碼相同的照片，現在的授權（可能已經補發過）；照片內容是不是同一張另外核對。"""
    grant_id = item.grant_id if item.grant_id in now.grants else now.by_code.get(item.code or "")
    photo_id = now.grants[grant_id]["photo_id"] if grant_id else None
    return now.grant_of[photo_id] if photo_id and now.photos[photo_id]["file"] == item.file else None


def _restored_terms(item: _Backup, sha256: str, now: Optional[Data], ledger: Ledger,
                    held_by: Optional[str]) -> Tuple[Optional[str], str, str]:
    """不能證明和目前主機的 held_by 是同一張照片時的 (取件碼, 狀態, 原因)。任何一邊已經撤銷或過期都算數。"""
    known_grants = [grant for grant in (
        now.grants[held_by] if held_by else None, now.grants.get(item.grant_id) if now else None, item.grant) if grant]
    for ended in (pickup_data.REVOKED, pickup_data.EXPIRED):
        if grant := next((grant for grant in known_grants if grant["state"] == ended), None):
            return (None if ended == pickup_data.REVOKED else item.code), ended, grant["reason"] or pickup_data.RESTORED
    known = ledger.find(item.code) if item.code else None
    if known and known[0] in pickup_records.PERMANENT or ledger.grant_ended(item.grant_id):
        return None, pickup_data.REVOKED, pickup_data.HISTORY
    code = item.code
    if known and not (known[1] is not None and known[1] == item.photo_id or known[2] is not None and known[2] == sha256):
        code = None  # 這個碼以前屬於另一張照片，或無法確認是同一張
    if now and code in now.by_code:
        holder = now.photos[now.grants[now.by_code[code]]["photo_id"]]
        # 目前主機優先：同一筆授權才沿用；舊格式的備份沒有識別碼，要靠內容證明是同一張
        same = item.grant_id == now.by_code[code] if item.grant_id else holder["sha256"] == sha256
        if holder["file"] != item.file or not same:
            code = None
    return code, pickup_data.HELD, pickup_data.RESTORED


def _codes_left_behind(now: Optional[Data], merged: Data, ledger: Ledger, backup: Optional[Data]) -> List[Entry]:
    """目前主機的取件碼，還原後已經沒有對應的照片：記入歷史，不再發給別人。任何一邊已經停用的，永遠不能再用。"""
    entries, sources = [], [data for data in (now, backup) if data]
    revoked = {grant_id for data in (*sources, merged) for grant_id, grant in data.grants.items() if grant["state"] == pickup_data.REVOKED}
    for data in sources:
        for grant_id, grant in data.grants.items():
            if grant["state"] == pickup_data.REVOKED and grant_id not in merged.grants:  # 已經停用、還原後卻沒有留下來
                entries += ledger.grant_entries(grant["photo_id"], {grant_id: grant})
            # 一邊知道它已經停用，另一邊還有原本的碼：現在才能把碼也記下來
            if grant["code"] and grant["code"] not in merged.by_code and (grant_id in revoked or ledger.grant_ended(grant_id)):
                entries.append(ledger.entry(grant["code"], pickup_records.ENDED, grant["photo_id"], data.photos[grant["photo_id"]]["sha256"]))
    for code, grant_id in now.by_code.items() if now else ():
        photo_id = now.grants[grant_id]["photo_id"]
        if code not in merged.by_code:
            ended = backup is not None and grant_id in backup.grants and backup.grants[grant_id]["state"] == pickup_data.REVOKED
            entries.append(ledger.entry(code, pickup_records.ENDED if ended else pickup_records.DELETED, photo_id, now.photos[photo_id]["sha256"]))
    return entries
