"""取件授權的資料模型：照片、授權與場次各有永久識別碼，以及「這筆授權現在能不能取件」的規則。

這裡只有資料與規則，不讀寫檔案。Data 建立之後就不再修改：要改時先 copy()，寫入成功才換上，
所以事件迴圈隨時可以直接讀取，不必等待正在寫檔的執行緒。
"""

import hashlib
import json
import re
import secrets
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from app import pickup_clock
from app.pickup_records import (
    Entry, Ledger, Others, Policy, check_format, check_others, encode_records, file_format, is_count, read_limited, valid_policy,
)

ACTIVE, HELD, REVOKED, EXPIRED = "active", "held", "revoked", "expired"
_STATES = frozenset((ACTIVE, HELD, REVOKED, EXPIRED))
CLOCK = "clock"  # refusal() 專用，不寫入檔案：主機時間不可信，無法確認限時取件有沒有過期

# 暫停的原因（後台的說明文字在 i18n.js 的 pickup.reason.*）
DATA_LOST = "data-lost"            # 授權檔遺失或損壞後重建
STALE = "stale"                    # 授權檔是舊的副本，或屬於另一份資料
GUARD_LOST = "guard-lost"          # 受保護資料夾的紀錄不見了，無法確認授權檔是不是最新
RESTORED = "restored"              # 還原備份時無法確認
DOWNGRADE = "downgrade"            # 舊版程式發出的取件碼，無法確認照片來源
INTAKE_UNKNOWN = "intake-unknown"  # 收到照片時無法確認收件政策
RESTARTED = "restarted"            # 已經到達，但處理完之前服務重新啟動，無法確認是不是同一個檔案
UNSEEN = "unseen"                  # 啟動時才發現，沒有到達紀錄：服務停止期間放入的，或紀錄遺失
LATE = "late"                      # 超過取件期限才收到
SESSION_REVOKED = "session-revoked"  # 整場停用之後才收到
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

Terms = Dict[str, Optional[int]]  # admin 明確指定的期限：{"until": UTC 秒}，或 {"until": None} 代表不限期限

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


def new_session(name: str, starts_at: int, ends_at: int, grace: int, request: str) -> Dict[str, Any]:
    """限時場次。until 是取件期限（結束時間加寬限期），所有期限判斷只看它。request 是建立時的要求代號，重送時認得出來。"""
    return {"until": ends_at + grace, "version": 1, "name": name, "starts_at": starts_at, "ends_at": ends_at, "grace": grace,
            "revoked": False, "expired": False, "created_at": starts_at, "request": request}


def _sessions() -> Dict[str, Any]:
    return {UNLIMITED: {"until": None, "version": 1}}


_TERMS = ("state", "reason", "session_id", "until", "unproven")  # 放寬期限會改變的授權欄位


_SEAL = re.compile(rb', "sha256": "([0-9a-f]{64})"\}$')


def seal(text: str) -> str:
    """在內容最後加上檢查碼：期限與場次只要缺了一欄或變了一個值，看起來仍然正確的內容可能就變成不限期限。"""
    return f'{text[:-1]}, "sha256": "{hashlib.sha256(text.encode("utf-8")).hexdigest()}"}}'


def intact(raw: bytes, data: Any) -> bool:
    """內容和寫入時完全相同。格式 1 沒有期限，也沒有檢查碼；有檢查碼就一定要相符。"""
    found = _SEAL.search(raw, max(0, len(raw) - 100))
    if found is None:
        return data["format"] == 1 and "sha256" not in data
    return hashlib.sha256(raw[:found.start()] + b"}").hexdigest() == found[1].decode("ascii")


def refuse_by_time(deadline: Optional[int], clock: pickup_clock.Reading) -> Optional[str]:
    """到期當下就拒絕。主機時間不可信時，只要有可能過期就拒絕；沒有期限的不看時間。"""
    if deadline is None:
        return None
    if clock.problem == pickup_clock.BEHIND:
        return CLOCK
    if clock.now >= deadline:
        return EXPIRED if clock.certain >= deadline else CLOCK
    return None


class Data:
    """一份完整的授權資料。by_file、by_code、grant_of 是由紀錄推出來的索引，不寫入檔案。"""

    __slots__ = ("store_id", "restrictions", "openings", "opening", "undo", "undo_terms", "limited", "intake", "sessions", "photos", "grants",
                 "hold_unrecorded", "history_gap", "to_record", "record_key", "other_records", "upgrade", "by_file", "by_code", "grant_of")

    def __init__(self, store_id: Optional[str] = None, intake: Policy = None) -> None:
        self.store_id = store_id or new_id()
        self.restrictions = 0
        self.openings = 0
        self.opening: List[str] = []         # 最近一次開放的授權；確認紀錄的次數跟上之前都不算數
        self.undo: Dict[str, Dict[str, Any]] = {}  # 最近一次確認修正版之前的照片紀錄，沒有完成時要回到這裡
        self.undo_terms: Dict[str, Any] = {}  # 最近一次放寬期限之前的場次與授權（terms_before()），沒有完成時要回到這裡
        # 有沒有用過限時取件：True 用過；False 確定沒有；None 紀錄遺失，無法確認。不是 False 時，不知道期限的照片都要由 admin 指定
        self.limited: Optional[bool] = False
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
        if grant["until"] is not None:
            self.limited = True
        if grant["code"]:
            self.by_code[grant["code"]] = grant_id
        return grant_id

    def change_photo(self, photo_id: str, **changes: Any) -> None:
        self.photos[photo_id] = {**self.photos[photo_id], **changes}

    def change_grant(self, grant_id: str, **changes: Any) -> None:
        old = self.grants[grant_id]
        if changes.get("until") is not None:
            self.limited = True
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

    # ── 期限（場次的規則在 pickup_sessions.py）────────────────

    def set_session(self, session_id: str, **changes: Any) -> None:
        """改變或加入一個場次；收件政策裡的期限只是副本，在這裡一起更新。"""
        old = self.sessions.get(session_id)
        self.sessions[session_id] = {**(old or {}), **changes, "version": old["version"] + 1 if old else 1}
        if self.intake and self.intake["session_id"] == session_id:
            self.set_intake(session_id)
        self.notice_limits()

    def set_intake(self, session_id: str) -> None:
        self.intake = {"session_id": session_id, "until": self.sessions[session_id]["until"]}

    def ended_sessions(self) -> Dict[str, str]:
        """已經停用或過期的場次，也記在確認紀錄：歷史紀錄寫不進去，或授權檔退回較早的副本時，仍然看得出來。"""
        return {session_id: REVOKED if session.get("revoked") else EXPIRED for session_id, session in self.sessions.items()
                if session.get("revoked") or session.get("expired")}

    def set_terms(self, grant_id: str, terms: Terms, **changes: Any) -> None:
        """指定這一筆自己的期限，或不限期限。"""
        session_id = self.grants[grant_id]["session_id"]
        if terms["until"] is None or session_id not in self.sessions:
            session_id = UNLIMITED
        self.change_grant(grant_id, session_id=session_id, until=terms["until"], unproven=False, **changes)

    def notice_limits(self) -> bool:
        if not self.limited and any(session["until"] is not None for session in self.sessions.values()):
            self.limited = True
        return self.limited is True

    def doubt_limits(self, grant_ids: Optional[Iterable[str]] = None) -> None:
        """不能證明是最新的資料：用過限時取件時，不能照著它的期限開放，要由 admin 重新指定。

        省略 grant_ids：整份授權檔不能證明是最新的，每一筆後來都可能縮短過。指定時是還原得來的，原本的期限保留，只有不限期限的不能相信。
        """
        if self.limited is False:
            return
        for grant_id in list(self.grants) if grant_ids is None else grant_ids:
            grant = self.grants[grant_id]
            if grant["state"] != REVOKED and (grant_ids is None or grant["session_id"] == UNLIMITED and grant["until"] is None):
                self.change_grant(grant_id, unproven=True)

    def expire(self, session_ids: Iterable[str], grant_ids: Iterable[str]) -> None:
        for session_id in session_ids:
            self.set_session(session_id, expired=True)
        for grant_id in grant_ids:
            self.change_grant(grant_id, state=EXPIRED)

    def due(self, certain: float) -> Tuple[List[str], List[str]]:
        """已經到期、還沒有記為過期的 (場次, 授權)。暫停中的只有自己的期限到了才記：場次的期限由場次記住。"""
        sessions = [session_id for session_id, session in self.sessions.items()
                    if session["until"] is not None and not session.get("expired") and certain >= session["until"]]
        over = {session_id for session_id, session in self.sessions.items() if session.get("expired")}.union(sessions)
        grants = [
            grant_id for grant_id, grant in self.grants.items()
            if (certain >= grant["until"] and grant["state"] in (ACTIVE, HELD) if grant["until"] is not None
                else grant["session_id"] in over and grant["state"] == ACTIVE)
        ]
        return sessions, grants

    def has_pending_limits(self) -> bool:
        return any(session["until"] is not None and not session.get("expired") for session in self.sessions.values()) \
            or any(grant["until"] is not None and grant["state"] in (ACTIVE, HELD) for grant in self.grants.values())

    def terms_before(self, changed: "Data") -> Dict[str, Any]:
        """changed 是由這份資料改出來的：記下所有不同的場次、收件政策與授權原本的內容，放寬沒有完成時可以完全回到這裡。

        同一個場次的授權大多有相同的原狀態，合在一起記。
        """
        groups: Dict[Tuple[Any, ...], List[str]] = {}
        for grant_id, grant in changed.grants.items():
            old = self.grants[grant_id]
            if old is not grant:
                groups.setdefault(tuple(old.get(name) for name in _TERMS), []).append(grant_id)
        return {
            "intake": self.intake,
            "sessions": {session_id: self.sessions.get(session_id) for session_id, session in changed.sessions.items()
                         if self.sessions.get(session_id) is not session},
            "grants": [[list(terms), grant_ids] for terms, grant_ids in groups.items()],
        }

    def restore_limits(self) -> None:
        """上次開放沒有完成：照片仍然暫停，但開放時指定的期限不算數，下次要重新選擇。期限後才收到的，仍然只能逐張開放。"""
        for (_state, reason, session_id, until, unproven), grant_ids in self.undo_terms.get("grants", []):
            for grant_id in grant_ids:
                if grant_id in self.grants and self.grants[grant_id]["state"] != REVOKED:
                    self.change_grant(grant_id, session_id=session_id, until=until, unproven=unproven,
                                      **({"reason": reason} if reason in (LATE, SESSION_REVOKED) else {}))

    def restore_terms(self) -> None:
        """上次放寬期限沒有完成：回到 terms_before() 記下的內容。之後又停用的照片不會恢復。"""
        self.intake = self.undo_terms["intake"]
        for session_id, session in self.undo_terms["sessions"].items():
            if session is None:
                self.sessions.pop(session_id, None)
            else:
                self.sessions[session_id] = session
        for terms, grant_ids in self.undo_terms["grants"]:
            for grant_id in grant_ids:
                if grant_id in self.grants and self.grants[grant_id]["state"] != REVOKED:
                    self.change_grant(grant_id, **dict(zip(_TERMS, terms)))

    def replace_grant(self, grant_id: str, code: str, issued_at: int, seen: int, terms: Optional[Terms] = None) -> str:
        """補發：同一張照片換一筆新的授權，沿用場次與期限，除非 admin 另外指定；原本的必須已經停用，留著保存前後關係。

        seen 是要求補發時原本授權的版本，同一個要求重送時才認得出來。
        """
        old = self.grants[grant_id]
        session_id = old["session_id"] if old["session_id"] in self.sessions else UNLIMITED
        grant = new_grant(old["photo_id"], code, session_id=session_id, until=old["until"], issued_at=issued_at)
        issued_id = new_id()
        self.grants[issued_id] = {**grant, "replaces": grant_id, "replaces_version": seen}
        if terms:
            self.set_terms(issued_id, terms)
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

    def needs_terms(self, grant: Dict[str, Any]) -> bool:
        """不知道原本有沒有期限，而且這台主機可能用過限時取件：要由 admin 指定期限，或明確選擇不限期限。"""
        return self.limited is not False and (bool(grant.get("unproven")) or grant["until"] is None and grant["session_id"] not in self.sessions)

    def session_revoked(self, grant: Dict[str, Any]) -> bool:
        return bool(self.sessions.get(grant["session_id"], {}).get("revoked"))

    def over(self, grant: Dict[str, Any], now: float) -> bool:
        """期限已過，或整場已經停用而沒有自己的期限：開放了也不能取件。"""
        if grant["until"] is None and (self.session_revoked(grant) or self.sessions.get(grant["session_id"], {}).get("expired")):
            return True
        deadline = self.deadline(grant)
        return grant["state"] == EXPIRED or deadline is not None and now >= deadline

    def deadline(self, grant: Dict[str, Any]) -> Optional[int]:
        """有單筆期限時只看單筆期限；否則看所屬場次。"""
        if grant["until"] is not None:
            return grant["until"]
        return self.sessions[grant["session_id"]]["until"] if grant["session_id"] in self.sessions else None

    def refusal(self, grant_id: str, clock: pickup_clock.Reading) -> Optional[str]:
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
        if grant["until"] is None:
            session = self.sessions[grant["session_id"]]
            if session.get("revoked"):
                return REVOKED
            if session.get("expired"):
                return EXPIRED
        return refuse_by_time(self.deadline(grant), clock)

    def usable(self) -> Iterator[Tuple[str, str]]:
        """目前可以取件的 (檔名, 取件碼)，也就是 photo_codes.json 的內容。"""
        clock = pickup_clock.read()
        for code, grant_id in self.by_code.items():
            if self.refusal(grant_id, clock) is None:
                yield self.photos[self.grants[grant_id]["photo_id"]]["file"], code

    # ── 檔案格式 ───────────────────────────────────────────

    def encode(self) -> str:
        head = json.dumps({
            "format": file_format(self.limited), "limited": self.limited, "store_id": self.store_id, "restrictions": self.restrictions,
            "openings": self.openings, "opening": self.opening, "undo": self.undo, **({"undo_terms": self.undo_terms} if self.undo_terms else {}),
            "intake": self.intake, "sessions": self.sessions,
            "hold_unrecorded": self.hold_unrecorded, "history_gap": self.history_gap,
            "to_record": self.to_record, "record_key": self.record_key if self.to_record else None,
            "other_records": self.other_records, "upgrade": self.upgrade,
        })
        text = f'{head[:-1]}, "photos": {encode_records(self.photos)}, "grants": {encode_records(self.grants)}}}'
        return text if file_format(self.limited) == 1 else seal(text)

    @classmethod
    def decode(cls, raw: Any) -> "Data":
        """內容不正確時拋出 ValueError、KeyError 或 TypeError；格式比這個版本新時拋出 NewerFormatError。"""
        check_format(raw["format"])
        data = cls(raw["store_id"], raw["intake"])
        for name in ("restrictions", "openings", "opening", "undo", "sessions", "photos", "grants", "hold_unrecorded", "history_gap"):
            setattr(data, name, raw[name])
        data.to_record = [tuple(entry) for entry in raw["to_record"]]
        data.record_key = raw.get("record_key")
        if data.record_key is not None:
            Ledger.from_key(data.record_key)
        data.other_records = check_others(raw.get("other_records", {}))
        data.upgrade = raw.get("upgrade")
        data.undo_terms = raw.get("undo_terms", {})
        data.limited = read_limited(raw)
        if data.limited is False and data.upgrade == PENDING:
            data.limited = None  # 還沒有人確認過這些照片的來源
        data._check()
        data.notice_limits()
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
        before = {session_id: session for session_id, session in self.undo_terms.get("sessions", {}).items() if session is not None}  # None：建立到一半，原本不存在
        for session_id, session in (*self.sessions.items(), *before.items()):
            if (session["until"] is None) is not (session_id == UNLIMITED) or type(session["until"]) not in (int, type(None)) or type(session["version"]) is not int \
                    or any(type(session.get(name, False)) is not bool for name in ("revoked", "expired")) \
                    or "name" in session and not (isinstance(session["name"], str) and isinstance(session["request"], str)
                                                  and all(is_count(session[name]) for name in ("starts_at", "ends_at", "grace", "created_at"))
                                                  and session["until"] <= session["ends_at"] + session["grace"]):
                raise ValueError("場次紀錄不正確")
        if self.undo_terms and not (valid_policy(self.undo_terms["intake"]) and all(
                len(terms) == len(_TERMS) and terms[0] in _STATES and isinstance(grant_ids, list) for terms, grant_ids in self.undo_terms["grants"])):
            raise ValueError("放寬之前的紀錄不正確")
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
                    or any(type(grant.get(name)) not in (int, type(None)) for name in ("replaces_version", "issued_at", "revoked_at")) \
                    or type(grant.get("unproven")) not in (bool, type(None)):
                raise ValueError("授權紀錄不正確")
