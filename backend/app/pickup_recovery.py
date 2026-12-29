"""啟動、還原與異常時，由手上的檔案決定每一筆取件授權的狀態。只計算，不寫檔。

原則：不能證明是最新、是同一張照片的授權就暫停，等 admin 確認；任何檔案遺失、損壞或版本不一致都不會放寬。
同樣的檔案重複計算，結果相同，所以寫到一半中斷時，下次啟動重做一次即可。

各檔案的權威性與寫入順序見 docs/configuration.md「取件授權的檔案」。
"""

import re
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from app import config, pickup_data, pickup_records
from app.pickup_data import Data
from app.pickup_records import Entry, Guard, Ledger

OK, MISSING, DAMAGED = "ok", "missing", "damaged"

FileInfo = Callable[[str], Optional[Tuple[int, int]]]  # 檔名 → (大小, 修改時間 ns)；不存在時 None


class CodesDamagedError(RuntimeError):
    """首次遷移時 photo_codes.json 不能讀取：它是唯一的依據，不可當成沒有取件碼。"""


class Files(NamedTuple):
    """讀到的檔案。讀取失敗（權限、磁碟）不會走到這裡，由 pickup_access 停止取件。"""
    access: Tuple[str, Optional[Data]]
    guard: Tuple[str, Optional[Guard]]
    ledger: Tuple[str, Optional[Ledger]]
    codes: Tuple[str, Dict[str, str]]
    private_dir_lost: bool = False


class Result(NamedTuple):
    data: Data
    ledger: Ledger
    entries: List[Entry]  # 要加入歷史碼紀錄的碼
    first: bool           # 首次遷移：先寫「遷移中」
    notes: List[str]


def intake_terms(data: Data, now: Optional[float] = None) -> Dict[str, Any]:
    """現在收到的照片要用的授權條件。無法確認政策或已超過期限時，照片照收，取件先暫停。"""
    policy = data.intake
    if policy is None or policy["session_id"] not in data.sessions:
        return {"session_id": None, "state": pickup_data.HELD, "reason": pickup_data.INTAKE_UNKNOWN}
    if policy["until"] is not None and (time.time() if now is None else now) >= policy["until"]:
        return {"session_id": policy["session_id"], "state": pickup_data.HELD, "reason": pickup_data.LATE}
    return {"session_id": policy["session_id"]}


def received_at(name: str, info: Optional[Tuple[int, int]]) -> Optional[int]:
    """系統收到照片的時間：檔名開頭的毫秒時間戳；沒有改名的相機檔案用修改時間。"""
    if re.match(config.INCOMING_NAME_PATTERN, name):
        return int(name[:13]) // 1000
    return info[1] // 1_000_000_000 if info else None


def _add(data: Data, name: str, code: Optional[str], info: Optional[Tuple[int, int]], **terms: Any) -> None:
    data.add(pickup_data.new_photo(name, *(info or (None, None)), None, received_at(name, info)),
             pickup_data.new_grant(pickup_data.new_id(), code, **terms))


def _first_migration(files: Files) -> bool:
    guard_state, guard = files.guard
    access_state, data = files.access
    if guard is not None and guard.state == pickup_records.MIGRATING:  # 上次遷移到一半
        return data is None or data.store_id != guard.store_id
    return (guard_state, access_state, files.ledger[0]) == (MISSING, MISSING, MISSING) and not files.private_dir_lost


def _migrate(files: Files, file_info: FileInfo) -> Result:
    if files.codes[0] == DAMAGED:
        raise CodesDamagedError("取件碼資料無法讀取，請先從備份復原")
    guard = files.guard[1]
    data = Data(guard.store_id if guard else None, dict(pickup_data.UNLIMITED_POLICY))
    for name, code in files.codes[1].items():
        _add(data, name, code, file_info(name), session_id=pickup_data.UNLIMITED)
    notes = [f"已將 {len(data.photos)} 張照片的取件碼轉成新的授權資料，取件碼不變"] if data.photos else []
    return Result(data, files.ledger[1] or Ledger.new(complete=True), [], True, notes)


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
        data.hold_all(pickup_data.GUARD_LOST)
        data.intake = None
        data.restrictions += 1
        return "取件授權的確認紀錄不見了，無法確認授權是不是最新，已暫停既有照片的取件"
    if data.store_id != guard.store_id or data.restrictions < guard.restrictions:
        data.hold_all(pickup_data.STALE)
        data.intake = None if data.store_id != guard.store_id else guard.intake
        data.store_id, data.restrictions = guard.store_id, max(data.restrictions, guard.restrictions) + 1
        return "取件授權資料是舊的副本，或屬於另一份資料，已暫停既有照片的取件"
    if data.openings > guard.openings:
        for grant_id in data.opening:
            if grant_id in data.grants:
                data.hold(grant_id, pickup_data.UNCONFIRMED)
        data.opening = []
        data.restrictions += 1
        data.intake = data.intake if data.intake == guard.intake else None
        return "上次開放取件沒有完成，已維持暫停"
    if data.intake != guard.intake:
        data.intake = None
        data.restrictions += 1
        return "收件政策的兩份紀錄不一致，新照片的取件先暫停"
    return None


def _apply_history(data: Data, ledger: Ledger) -> int:
    """歷史碼紀錄比授權檔先寫入：已經記入的，授權檔還沒跟上時也算數。"""
    changed = 0
    for grant_id, grant in list(data.grants.items()):
        known = ledger.find(grant["code"]) if grant["code"] else None
        if known is None or known[0] == pickup_records.REOPENED:
            continue
        sha256 = data.photos[grant["photo_id"]]["sha256"]
        if known[0] in (pickup_records.ENDED, pickup_records.REFUSED):
            data.revoke(grant_id, pickup_data.HISTORY)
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

    舊版替暫停中的照片補發的碼不採用。舊版期間新拍的照片，要能確認是那段期間收到、收件政策明確，而且歷史碼
    紀錄完整，才保留取件；其餘先暫停。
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
        received = received_at(name, info)
        known = bool(re.match(config.INCOMING_NAME_PATTERN, name)) and data.saved_at and received >= data.saved_at
        if "state" not in terms and not (known and ledger.complete and not data.history_gap):
            terms = {**terms, "state": pickup_data.HELD, "reason": pickup_data.DOWNGRADE}
        _add(data, name, code, info, **terms)
    return entries


def resolve(files: Files, file_info: FileInfo) -> Result:
    if _first_migration(files):
        return _migrate(files, file_info)
    guard = files.guard[1]
    notes = []
    ledger = files.ledger[1]
    if ledger is None:
        ledger = Ledger.new(complete=False)
        notes.append("歷史取件碼紀錄遺失或損壞，已重新建立；不能保證記得所有用過的取件碼")
    elif guard is not None and len(ledger.entries) < guard.history:
        ledger = Ledger(ledger.key, False, ledger.entries)
        notes.append("歷史取件碼紀錄比上次少，不能保證記得所有用過的取件碼")
    data = files.access[1]
    if data is None and guard is not None and guard.state == pickup_records.EMPTY:
        data = Data(guard.store_id, guard.intake)  # 照片已由管理員清空
        data.restrictions, data.openings = guard.restrictions, guard.openings
        data.hold_unrecorded = pickup_data.DATA_LOST if files.codes[0] == DAMAGED else None
    elif data is None:
        result = _rebuild(files, ledger, file_info)
        return result._replace(notes=notes + result.notes)
    else:
        data = data.copy()
        if note := _check_freshness(data, guard):
            notes.append(note)
        if changed := _apply_history(data, ledger):
            data.restrictions += 1
            notes.append(f"{changed} 筆取件授權依歷史碼紀錄停用或暫停")
    if guard is not None:
        data.openings = max(data.openings, guard.openings)
    entries, data.to_record = list(data.to_record), []
    before = len(data.photos)
    entries += _follow_codes(data, files.codes[1], ledger, file_info)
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


def _backup_photos(data: Optional[Data], codes: Dict[str, str]) -> List[_Backup]:
    if data is None:
        return [_Backup(name, code) for name, code in codes.items()]
    return [
        _Backup(photo["file"], data.grants[data.grant_of[photo_id]]["code"], photo_id, data.grant_of[photo_id],
                data.grants[data.grant_of[photo_id]])
        for photo_id, photo in data.photos.items()
    ]


def matching_names(current: Optional[Result], backup: Optional[Data], codes: Dict[str, str], sizes: Dict[str, int]) -> List[str]:
    """需要計算目前檔案雜湊才能確認身分的照片：兩邊檔名、大小相同，但還沒有雜湊。"""
    if current is None:
        return []
    names = (item.file for item in _backup_photos(backup, codes))
    photos = {name: current.data.photos[current.data.by_file[name]] for name in names if name in current.data.by_file}
    return [name for name, photo in photos.items() if photo["sha256"] is None and photo["size"] == sizes.get(name)]


def merge(current: Optional[Result], backup: Optional[Data], codes: Dict[str, str],
          files: Dict[str, Tuple[int, str]], hashes: Dict[str, str]) -> Data:
    """還原後的授權資料：和目前主機確定是同一筆的沿用目前狀態，其餘暫停。

    current 是目前主機的資料，沒有或讀不到時為 None；files 是備份裡照片的 (大小, SHA-256)；
    hashes 是 matching_names() 那些照片目前的雜湊。
    """
    now = current.data if current else None
    ledger = current.ledger if current else None
    merged = Data(now.store_id if now else None, now.intake if now else None)
    merged.restrictions, merged.openings = (now.restrictions + 1, now.openings) if now else (1, 0)
    merged.hold_unrecorded = pickup_data.RESTORED  # 備份裡沒有取件碼的照片
    if now:
        merged.sessions, merged.history_gap, merged.saved_at = dict(now.sessions), now.history_gap, now.saved_at
    for item in _backup_photos(backup, codes):
        if item.file not in files:  # 備份裡沒有這張照片的檔案
            continue
        size, sha256 = files[item.file]
        if now and (same := _same_grant(now, item, size, sha256, hashes)):
            photo_id, grant_id = same
            photo = {**now.photos[photo_id], "sha256": sha256, "mtime_ns": None}
            merged.add(photo, dict(now.grants[grant_id]), grant_id)
            continue
        code, state, reason = _restored_terms(item, sha256, now, ledger)
        if code in merged.by_code:
            code = None
        photo_id = item.photo_id if item.photo_id and item.photo_id not in merged.photos else pickup_data.new_id()
        grant = pickup_data.new_grant(photo_id, code, session_id=None, state=state, reason=reason)
        if item.grant:
            session = item.grant["session_id"]
            # 場次在這台主機可能不存在：把期限記在這一筆，之後開放也不會變成不限期限
            grant.update(until=backup.deadline(item.grant), issued_at=item.grant.get("issued_at"),
                         session_id=session if session in merged.sessions else None)
        photo = pickup_data.new_photo(item.file, size, None, sha256, received_at(item.file, None))
        merged.add(photo, grant, item.grant_id if item.grant_id not in merged.grants else None)
    if now and ledger:
        merged.to_record = list(current.entries) + _codes_left_behind(now, merged, ledger)
    return merged


def _same_grant(now: Data, item: _Backup, size: int, sha256: str, hashes: Dict[str, str]) -> Optional[Tuple[str, str]]:
    """備份裡的這一筆是不是目前主機的同一筆授權：識別碼或取件碼相同，而且檔名、大小與內容都相同。"""
    grant_id = item.grant_id if item.grant_id in now.grants else now.by_code.get(item.code or "")
    if grant_id is None:
        return None
    grant = now.grants[grant_id]
    photo = now.photos[grant["photo_id"]]
    if (photo["file"], photo["size"]) != (item.file, size) or (photo["sha256"] or hashes.get(item.file)) != sha256:
        return None
    return grant["photo_id"], grant_id


def _restored_terms(item: _Backup, sha256: str, now: Optional[Data], ledger: Optional[Ledger]) -> Tuple[Optional[str], str, str]:
    """目前主機沒有同一筆授權時的 (取件碼, 狀態, 原因)。"""
    ended = item.grant["state"] if item.grant and item.grant["state"] in (pickup_data.REVOKED, pickup_data.EXPIRED) else None
    if ended:
        return (None if ended == pickup_data.REVOKED else item.code), ended, item.grant["reason"] or pickup_data.RESTORED
    known = ledger.find(item.code) if ledger and item.code else None
    if known and known[0] in (pickup_records.ENDED, pickup_records.REFUSED):
        return None, pickup_data.REVOKED, pickup_data.HISTORY
    code = item.code
    if known and not (known[1] is not None and known[1] == item.photo_id or known[2] is not None and known[2] == sha256):
        code = None  # 這個碼以前屬於另一張照片，或無法確認是同一張
    if now and code in now.by_code:
        holder = now.photos[now.grants[now.by_code[code]]["photo_id"]]
        if holder["file"] != item.file:  # 目前主機優先
            code = None
    return code, pickup_data.HELD, pickup_data.RESTORED


def _codes_left_behind(now: Data, merged: Data, ledger: Ledger) -> List[Entry]:
    """目前主機的取件碼，還原後已經沒有對應的照片：記入歷史，不再發給別人。"""
    entries = []
    for code, grant_id in now.by_code.items():
        photo_id = now.grants[grant_id]["photo_id"]
        if code not in merged.by_code:
            entries.append(ledger.entry(code, pickup_records.DELETED, photo_id, now.photos[photo_id]["sha256"]))
    return entries
