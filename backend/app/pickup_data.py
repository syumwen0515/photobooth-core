"""取件授權的資料模型：照片、授權與場次各有永久識別碼，以及「這筆授權現在能不能取件」的規則。

這裡只有資料與規則，不讀寫檔案。Data 建立之後就不再修改：要改時先 copy()，寫入成功才換上，
所以事件迴圈隨時可以直接讀取，不必等待正在寫檔的執行緒。
"""

import json
import secrets
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

from app import config
from app.pickup_records import Entry, Ledger, NewerFormatError, Others, Policy, check_others, encode_records, is_count, valid_policy

ACTIVE, HELD, REVOKED, EXPIRED = "active", "held", "revoked", "expired"
_STATES = frozenset((ACTIVE, HELD, REVOKED, EXPIRED))

# 暫停的原因（後台的說明文字在 i18n.js 的 pickup.reason.*）
DATA_LOST = "data-lost"            # 授權檔遺失或損壞後重建
STALE = "stale"                    # 授權檔是舊的副本，或屬於另一份資料
GUARD_LOST = "guard-lost"          # 受保護資料夾的紀錄不見了，無法確認授權檔是不是最新
RESTORED = "restored"              # 還原備份時無法確認
DOWNGRADE = "downgrade"            # 舊版程式發出的取件碼，無法確認照片來源
INTAKE_UNKNOWN = "intake-unknown"  # 收到照片時無法確認收件政策
LATE = "late"                      # 超過取件期限才收到
UNCONFIRMED = "unconfirmed"        # 開放到一半中斷
HISTORY = "history"                # 歷史碼紀錄顯示這個取件碼已經結束
UPGRADE = "upgrade"                # 沒有授權紀錄的既有照片：等 admin 確認是第一次升級
PREPARED = "prepared"              # 退回舊版之前先全部暫停，回到新版後由 admin 開放

# 停用的原因
MANUAL = "manual"                  # 由後台停用
REISSUED = "reissued"              # 為了補發新的取件碼；仍是照片目前的授權時，代表補發沒有完成
INTERRUPTED = "interrupted"        # 停用或補發寫到一半中斷，依歷史碼紀錄維持停用；分不出是哪一種

# Data.upgrade：這份資料由沒有授權紀錄的既有照片建立，來源要由 admin 確認一次
PENDING, CONFIRMED = "pending", "confirmed"

FileInfo = Optional[Tuple[int, int, int]]  # (大小, 修改時間 ns, 改變時間)，改變時間見 file_times.py；檔案不存在時 None

UNLIMITED = "unlimited"
UNLIMITED_POLICY: Dict[str, Any] = {"session_id": UNLIMITED, "until": None}


def new_id() -> str:
    return secrets.token_hex(8)


def new_photo(file: str, info: FileInfo, sha256: Optional[str], received_at: Optional[int]) -> Dict[str, Any]:
    return {"file": file, **file_fields(info), "sha256": sha256, "received_at": received_at}


def file_fields(info: FileInfo) -> Dict[str, Optional[int]]:
    size, mtime_ns, changed_ns = info or (None, None, None)
    return {"size": size, "mtime_ns": mtime_ns, "changed_ns": changed_ns}


def new_grant(photo_id: str, code: Optional[str], *, session_id: Optional[str], state: str = ACTIVE, reason: Optional[str] = None,
              until: Optional[int] = None, issued_at: Optional[int] = None) -> Dict[str, Any]:
    return {"photo_id": photo_id, "session_id": session_id, "code": code, "state": state, "until": until, "issued_at": issued_at,
            "revoked_at": None, "reason": reason, "replaces": None, "version": 1}


def _sessions() -> Dict[str, Any]:
    return {UNLIMITED: {"until": None, "version": 1}}


class Data:
    """一份完整的授權資料。by_file、by_code、grant_of 是由紀錄推出來的索引，不寫入檔案。"""

    __slots__ = ("store_id", "restrictions", "openings", "opening", "undo", "intake", "sessions", "photos", "grants",
                 "hold_unrecorded", "history_gap", "to_record", "record_key", "other_records", "upgrade", "by_file", "by_code", "grant_of")

    def __init__(self, store_id: Optional[str] = None, intake: Policy = None) -> None:
        self.store_id = store_id or new_id()
        self.restrictions = 0
        self.openings = 0
        self.opening: List[str] = []         # 最近一次開放的授權；確認紀錄的次數跟上之前都不算數
        self.undo: Dict[str, Dict[str, Any]] = {}  # 最近一次確認修正版之前的照片紀錄，沒有完成時要回到這裡
        self.intake = intake
        self.sessions = _sessions()
        self.photos: Dict[str, Dict[str, Any]] = {}
        self.grants: Dict[str, Dict[str, Any]] = {}
        self.hold_unrecorded: Optional[str] = None  # 剛重建或還原：資料夾裡還沒有紀錄的照片以這個原因暫停
        self.history_gap = False             # 有取件碼沒能記入歷史
        self.to_record: List[Entry] = []     # 還沒能記入歷史碼紀錄的，和授權一起保存；寫入成功才移除
        self.record_key: Optional[str] = None  # to_record 的指紋屬於哪一份歷史紀錄（它的金鑰）；沒有待補記時不必理會
        self.other_records: Others = {}      # 還原得來、屬於別份歷史紀錄的永久停用；同樣等寫入歷史紀錄後移除
        self.upgrade: Optional[str] = None   # PENDING、CONFIRMED（剛確認，確認紀錄跟上之前不算數），或不需要確認
        self.by_file: Dict[str, str] = {}
        self.by_code: Dict[str, str] = {}
        self.grant_of: Dict[str, str] = {}

    def copy(self) -> "Data":
        other = Data.__new__(Data)
        for name in Data.__slots__:
            value = getattr(self, name)
            setattr(other, name, value.copy() if isinstance(value, (dict, list)) else value)
        return other

    # ── 修改（只對 copy() 出來的資料使用）────────────────────

    def add(self, photo: Dict[str, Any], grant: Dict[str, Any], grant_id: Optional[str] = None) -> str:
        photo_id, grant_id = grant["photo_id"], grant_id or new_id()
        self.photos[photo_id], self.by_file[photo["file"]] = photo, photo_id
        self.grants[grant_id], self.grant_of[photo_id] = grant, grant_id
        if grant["code"]:
            self.by_code[grant["code"]] = grant_id
        return grant_id

    def change_photo(self, photo_id: str, **changes: Any) -> None:
        self.photos[photo_id] = {**self.photos[photo_id], **changes}

    def change_grant(self, grant_id: str, **changes: Any) -> None:
        old = self.grants[grant_id]
        if "code" in changes and old["code"] and changes["code"] != old["code"]:
            self.by_code.pop(old["code"], None)
        self.grants[grant_id] = {**old, **changes, "version": old["version"] + 1}

    def hold(self, grant_id: str, reason: str) -> bool:
        """暫停有效的授權；已撤銷、過期或原本就暫停的不變。"""
        if self.grants[grant_id]["state"] != ACTIVE:
            return False
        self.change_grant(grant_id, state=HELD, reason=reason)
        return True

    def hold_all(self, reason: str) -> None:
        for grant_id in list(self.grants):
            self.hold(grant_id, reason)

    def awaiting_upgrade(self) -> List[str]:
        """等 admin 確認是第一次升級的授權。"""
        if self.upgrade != PENDING:
            return []
        return [grant_id for grant_id, grant in self.grants.items() if grant["state"] == HELD and grant["reason"] == UPGRADE]

    def refuse_upgrade(self, reason: str) -> None:
        """已經知道不是第一次升級：改用一般的暫停，之後不能再用一次確認全部開放。"""
        for grant_id in self.awaiting_upgrade():
            self.change_grant(grant_id, reason=reason)
        self.upgrade = None

    def revoke(self, grant_id: str, reason: str) -> None:
        self.change_grant(grant_id, state=REVOKED, code=None, reason=reason, revoked_at=int(time.time()))

    def replace_grant(self, grant_id: str, code: str, issued_at: int, seen: int) -> str:
        """補發：同一張照片換一筆新的授權，沿用場次與期限；原本的必須已經停用，留著保存前後關係。

        seen 是要求補發時原本授權的版本，同一個要求重送時才認得出來。
        """
        old = self.grants[grant_id]
        session_id = old["session_id"] if old["session_id"] in self.sessions else UNLIMITED
        grant = new_grant(old["photo_id"], code, session_id=session_id, until=old["until"], issued_at=issued_at)
        issued_id = new_id()
        self.grants[issued_id] = {**grant, "replaces": grant_id, "replaces_version": seen}
        self.grant_of[old["photo_id"]] = issued_id
        self.by_code[code] = issued_id
        return issued_id

    def ended_grants(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """每張照片以前的授權：photo_id → {grant_id: 授權}，不含目前的那一筆。全部都已經停用。"""
        found: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for grant_id, grant in self.grants.items():
            if self.grant_of[grant["photo_id"]] != grant_id:
                found.setdefault(grant["photo_id"], {})[grant_id] = grant
        return found

    def drop_photos(self, photo_ids: List[str]) -> None:
        """一次移除多張：逐張尋找它的授權會隨張數變成平方時間。"""
        gone = set(photo_ids)
        for photo_id in gone:
            photo = self.photos.pop(photo_id)
            if self.by_file.get(photo["file"]) == photo_id:
                del self.by_file[photo["file"]]
            self.grant_of.pop(photo_id, None)
        for grant_id in [grant_id for grant_id, grant in self.grants.items() if grant["photo_id"] in gone]:
            self._drop_grant(grant_id)

    def _drop_grant(self, grant_id: str) -> None:
        code = self.grants.pop(grant_id)["code"]
        if code and self.by_code.get(code) == grant_id:
            del self.by_code[code]

    # ── 查詢 ───────────────────────────────────────────────

    def current(self, filename: str) -> Optional[Tuple[str, str]]:
        """檔名目前的 (photo_id, grant_id)。"""
        photo_id = self.by_file.get(filename)
        return None if photo_id is None else (photo_id, self.grant_of[photo_id])

    def limit_unknown(self, grant: Dict[str, Any]) -> bool:
        """屬於某個場次，但場次紀錄不在、也沒有單筆期限：不知道原本什麼時候到期，不能當成不限期限。"""
        return grant["session_id"] is not None and grant["session_id"] not in self.sessions and grant["until"] is None

    def deadline(self, grant: Dict[str, Any]) -> Optional[int]:
        """有單筆期限時只看單筆期限；否則看所屬場次。"""
        if grant["until"] is not None:
            return grant["until"]
        return self.sessions[grant["session_id"]]["until"] if grant["session_id"] in self.sessions else None

    def refusal(self, grant_id: str, now: float) -> Optional[str]:
        """不能取件的原因；可以取件時回傳 None。檔案本身由 pickup_access 另外檢查。"""
        grant = self.grants[grant_id]
        photo = self.photos.get(grant["photo_id"])
        if photo is None:
            return "missing"
        if grant["state"] != ACTIVE:  # 已撤銷、過期與暫停；不認識的狀態在讀檔時就拒絕
            return grant["state"]
        if photo.get("changed"):
            return HELD
        if grant["session_id"] not in self.sessions:
            return HELD
        deadline = self.deadline(grant)
        if deadline is not None and now >= deadline:
            return EXPIRED
        return None

    def usable(self) -> Iterator[Tuple[str, str]]:
        """目前可以取件的 (檔名, 取件碼)，也就是 photo_codes.json 的內容。"""
        now = time.time()
        for code, grant_id in self.by_code.items():
            if self.refusal(grant_id, now) is None:
                yield self.photos[self.grants[grant_id]["photo_id"]]["file"], code

    # ── 檔案格式 ───────────────────────────────────────────

    def encode(self) -> str:
        head = json.dumps({
            "format": config.PICKUP_FORMAT_VERSION, "store_id": self.store_id, "restrictions": self.restrictions,
            "openings": self.openings, "opening": self.opening, "undo": self.undo, "intake": self.intake, "sessions": self.sessions,
            "hold_unrecorded": self.hold_unrecorded, "history_gap": self.history_gap,
            "to_record": self.to_record, "record_key": self.record_key if self.to_record else None,
            "other_records": self.other_records, "upgrade": self.upgrade,
        })
        return f'{head[:-1]}, "photos": {encode_records(self.photos)}, "grants": {encode_records(self.grants)}}}'

    @classmethod
    def decode(cls, raw: Any) -> "Data":
        """內容不正確時拋出 ValueError、KeyError 或 TypeError；格式比這個版本新時拋出 NewerFormatError。"""
        if type(raw["format"]) is int and raw["format"] > config.PICKUP_FORMAT_VERSION:
            raise NewerFormatError("取件授權資料由較新的版本建立，這個版本不能使用")
        if raw["format"] != config.PICKUP_FORMAT_VERSION:
            raise ValueError("格式不正確")
        data = cls(raw["store_id"], raw["intake"])
        for name in ("restrictions", "openings", "opening", "undo", "sessions", "photos", "grants", "hold_unrecorded", "history_gap"):
            setattr(data, name, raw[name])
        data.to_record = [tuple(entry) for entry in raw["to_record"]]
        data.record_key = raw.get("record_key")
        if data.record_key is not None:
            Ledger.from_key(data.record_key)
        data.other_records = check_others(raw.get("other_records", {}))
        data.upgrade = raw.get("upgrade")
        data._check()
        for photo_id, photo in data.photos.items():
            if data.by_file.setdefault(photo["file"], photo_id) != photo_id:
                raise ValueError("檔名重複")
        for grant_id, grant in data.grants.items():
            if grant["code"] and data.by_code.setdefault(grant["code"], grant_id) != grant_id:
                raise ValueError("取件碼重複")
            previous = data.grants.get(data.grant_of.get(grant["photo_id"], ""))
            if previous is None or previous["state"] == REVOKED:
                data.grant_of[grant["photo_id"]] = grant_id
            elif grant["state"] != REVOKED:
                raise ValueError("同一張照片有兩筆授權")
        if data.grant_of.keys() != data.photos.keys():
            raise ValueError("照片與授權對不起來")
        return data

    def _check(self) -> None:
        if not isinstance(self.store_id, str) or not valid_policy(self.intake) \
                or not all(map(is_count, (self.restrictions, self.openings))) \
                or not (self.hold_unrecorded is None or isinstance(self.hold_unrecorded, str)) or type(self.history_gap) is not bool \
                or self.upgrade not in (None, PENDING, CONFIRMED) \
                or not isinstance(self.opening, list) or any(len(entry) != 4 for entry in self.to_record):
            raise ValueError("內容不正確")
        for session in self.sessions.values():
            if session["until"] is not None and type(session["until"]) is not int:
                raise ValueError("場次期限不正確")
        for photo in (*self.photos.values(), *self.undo.values()):
            if not isinstance(photo["file"], str) or not all(photo[key] is None or type(photo[key]) is int for key in ("size", "mtime_ns")) \
                    or type(photo.get("changed_ns")) not in (int, type(None)) \
                    or not (photo["sha256"] is None or isinstance(photo["sha256"], str)):
                raise ValueError("照片紀錄不正確")
            if (change := photo.get("changed")) is not None and not (
                type(change["at"]) is int
                and all(change.get(key) is None or type(change[key]) is int for key in ("size", "mtime_ns", "changed_ns"))
            ):
                raise ValueError("照片變動紀錄不正確")
        for grant in self.grants.values():
            if grant["state"] not in _STATES or not (grant["code"] is None or isinstance(grant["code"], str)) \
                    or not (grant["until"] is None or type(grant["until"]) is int) or type(grant["version"]) is not int \
                    or not (grant["session_id"] is None or isinstance(grant["session_id"], str)) or "reason" not in grant \
                    or type(grant.get("replaces_version")) not in (int, type(None)):
                raise ValueError("授權紀錄不正確")
