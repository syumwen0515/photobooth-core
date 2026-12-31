"""受保護資料夾裡的兩份取件紀錄，用來判斷 storage 裡的授權資料能不能採用。

- 確認紀錄（pickup-guard.json）：遷移是否完成、這份資料的代號、收緊權限的次數，以及目前的收件政策。
- 歷史碼紀錄（pickup-ledger.json）：不能再發給其他照片的取件碼。只存指紋；取件碼很短，拿到整個資料夾的人
  仍可反推，指紋的用途是避免直接看到內容。

storage 的授權檔不見、損壞或換成舊的時，靠這裡看得出來。兩份都不進備份。
"""

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

from app import config, private_dir

_GUARD_LABEL = "取件授權的確認紀錄"
_LEDGER_LABEL = "歷史取件碼紀錄"

MIGRATING, COMPLETE, EMPTY = "migrating", "complete", "empty"  # EMPTY：照片已由管理員清空，沒有授權檔是正常的

# 歷史碼的原因
ENDED = "r"       # 已撤銷或被另一張照片取代：永遠不能再用
DELETED = "d"     # 照片已刪除：只有同一張照片從備份還原、並由 admin 開放時才能再用
REOPENED = "x"    # 上面那種情況已經開放：由原本的照片使用中
REFUSED = "n"     # 舊版程式自動補發、沒有採用的碼
_REASONS = frozenset((ENDED, DELETED, REOPENED, REFUSED))
PERMANENT = frozenset((ENDED, REFUSED))  # 永遠不能再用的碼
REVOKED, EXPIRED = "revoked", "expired"  # 授權與場次的狀態，同 pickup_data
_GRANT = "grant:"  # 歷史紀錄裡，授權識別碼的指紋和取件碼的分開
_SESSION = "session:"  # 整場停用的場次，同樣只存指紋

Policy = Optional[Dict[str, Any]]                      # {"session_id", "until"}；None 代表無法確認
Entry = Tuple[str, str, Optional[str], Optional[str]]  # (取件碼指紋, 原因, photo_id, 照片的 SHA-256)
Others = Dict[str, Dict[str, List[Optional[str]]]]     # 別份歷史紀錄的金鑰 → 它永久停用的指紋；指紋要用原本的金鑰才認得出來


class DamagedError(ValueError):
    """檔案存在，但內容不能採用。讀不到（權限、磁碟）則是 PrivateDirError，兩者的處理不同。"""


class NewerFormatError(RuntimeError):
    """由較新的版本寫入：不可當成損壞重建，也不可覆寫。"""


class LedgerFullError(RuntimeError):
    """歷史碼紀錄已達上限；舊紀錄全部保留，新的沒有寫入。"""


class Guard(NamedTuple):
    state: str
    store_id: str
    restrictions: int = 0    # 收緊權限的次數；storage 的次數比較小就是舊的副本
    openings: int = 0        # 已完成的開放次數；storage 的次數比較大代表開放沒有完成
    history: int = 0         # 歷史碼紀錄至少該有幾筆
    intake: Policy = None
    limited: Optional[bool] = False  # 同 Data.limited：授權檔遺失時，才知道照片可能有期限
    ended: Dict[str, str] = {}  # Data.ended_sessions()

    def encode(self) -> bytes:
        return json.dumps({"format": file_format(self.limited), **self._asdict()}).encode("ascii")


def file_format(limited: Optional[bool]) -> int:
    """確定沒有用過限時取件才寫成格式 1，仍可退回舊版。用過或無法確認的寫成格式 2：舊版會停止取件，不會把它們當成不限期限。"""
    return 1 if limited is False else config.PICKUP_FORMAT_VERSION


def check_format(value: Any) -> None:
    if type(value) is int and value > config.PICKUP_FORMAT_VERSION:
        raise NewerFormatError("取件授權資料由較新的版本建立，這個版本不能使用")
    if type(value) is not int or value < 1:
        raise ValueError("格式不正確")


def read_limited(data: Dict[str, Any]) -> Optional[bool]:
    """格式 1 沒有這個欄位時，是不能設定期限的版本寫的。"""
    value = data.get("limited", data["format"] > 1)
    if value not in (True, False, None) or type(value) not in (bool, type(None)):
        raise ValueError("內容不正確")
    return value


def valid_policy(value: Any) -> bool:
    if value is None:
        return True
    return (
        isinstance(value, dict) and isinstance(value.get("session_id"), str) and "until" in value
        and (value["until"] is None or type(value["until"]) is int)
    )


def is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _parse(raw: bytes) -> Dict[str, Any]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("格式不正確")
    check_format(data.get("format"))
    return data


def read_guard() -> Optional[Guard]:
    raw = private_dir.read_file(config.PICKUP_GUARD_FILE_NAME, _GUARD_LABEL)
    if raw is None:
        return None
    try:
        data = _parse(raw)
        guard = Guard(*(data[name] for name in Guard._fields if name not in ("limited", "ended")), read_limited(data), data.get("ended", {}))
        if guard.state not in (MIGRATING, COMPLETE, EMPTY) or not isinstance(guard.store_id, str) or not valid_policy(guard.intake) \
                or not all(map(is_count, (guard.restrictions, guard.openings, guard.history))) \
                or not isinstance(guard.ended, dict) or not set(guard.ended.values()) <= {REVOKED, EXPIRED}:
            raise ValueError("內容不正確")
        return guard
    except (ValueError, KeyError, RecursionError) as exc:
        raise DamagedError(f"{_GUARD_LABEL}已損壞") from exc


def write_guard(guard: Guard) -> None:
    private_dir.replace_file(config.PICKUP_GUARD_FILE_NAME, guard.encode(), _GUARD_LABEL)


def find_elsewhere(others: Others, text: str) -> Optional[List[Optional[str]]]:
    for key, entries in others.items():
        if known := entries.get(_fingerprint(base64.b64decode(key), text)):
            return known
    return None


def merge_others(first: Others, second: Others) -> Others:
    return {key: {**first.get(key, {}), **second.get(key, {})} for key in (*first, *second)}


def count_others(others: Others) -> int:
    return sum(map(len, others.values()))


def check_others(value: Any) -> Others:
    """格式不正確時拋出 ValueError。"""
    if not isinstance(value, dict) or not all(
            isinstance(entries, dict) and all(_valid_entry(entry) and entry[0] in PERMANENT for entry in entries.values())
            for entries in value.values()):
        raise ValueError("別份歷史紀錄的內容不正確")
    for key in value:
        _decode_key(key)
    return value


def _fingerprint(key: bytes, text: str) -> str:
    return hmac.digest(key, text.encode("utf-8"), "sha256").hex()[:32]


def _decode_key(encoded: str) -> bytes:
    key = base64.b64decode(encoded, validate=True)
    if len(key) != hashlib.sha256().digest_size:
        raise ValueError("金鑰長度不正確")
    return key


class Ledger:
    """歷史碼紀錄。complete=False 代表曾經遺失，不能保證記得所有用過的取件碼。"""

    def __init__(self, key: bytes, complete: bool, entries: Dict[str, List[Optional[str]]],
                 others: Optional[Others] = None, limited: Optional[bool] = False) -> None:
        self.key, self.complete, self.entries = key, complete, entries
        self.limited = limited  # 同 Data.limited
        self.others: Others = others or {}  # 由別台主機的備份得知、還不知道取件碼的永久停用
        self.size = 0  # 最近一次讀寫的位元組數
        self._text: Optional[str] = None  # entries 的 JSON（不含大括號）；紀錄只會增加，不必每刪一張照片就全部重新轉換

    @classmethod
    def new(cls, *, complete: bool) -> "Ledger":
        return cls(secrets.token_bytes(32), complete, {})

    @classmethod
    def from_key(cls, encoded: str) -> "Ledger":
        """歷史紀錄不見或損壞時，用還沒補記的紀錄所屬的金鑰重建；換成新的金鑰就認不出那些指紋。格式錯誤時拋出 ValueError。"""
        return cls(_decode_key(encoded), False, {})

    def encoded_key(self) -> str:
        return base64.b64encode(self.key).decode("ascii")

    def fingerprint(self, code: str) -> str:
        return _fingerprint(self.key, code)

    def find(self, code: str) -> Optional[List[Optional[str]]]:
        known = self.entries.get(self.fingerprint(code))
        if known and known[0] in PERMANENT or not self.others:
            return known
        return find_elsewhere(self.others, code) or known

    def count(self) -> int:
        return len(self.entries) + count_others(self.others)

    def entry(self, code: str, reason: str, photo_id: Optional[str] = None, sha256: Optional[str] = None) -> Entry:
        return self.fingerprint(code), reason, photo_id, sha256

    def grant_entries(self, photo_id: str, grants: Dict[str, Dict[str, Any]], sha256: Optional[str] = None) -> List[Entry]:
        """照片與授權即將移除時，記下永久停用的授權。由別台主機的備份得知的停用沒有取件碼可記，只能靠識別碼認出來。"""
        return [self.entry(_GRANT + grant_id, ENDED, photo_id, sha256) for grant_id, grant in grants.items() if grant["state"] == REVOKED]

    def session_entry(self, session_id: str) -> Entry:
        """整場停用：和場次裡的取件碼同一次寫入，之後授權檔沒有跟上或退回舊的副本時，場次仍然是停用的。"""
        return self.entry(_SESSION + session_id, ENDED)

    def session_ended(self, session_id: str) -> bool:
        return self.find(_SESSION + session_id) is not None

    def grant_ended(self, grant_id: Optional[str]) -> bool:
        known = self.find(_GRANT + grant_id) if grant_id else None
        return known is not None and known[0] in PERMANENT

    def with_entries(self, added: Iterable[Entry]) -> "Ledger":
        """加入後的新紀錄。永遠不能再用的碼，不會因為後來的紀錄而變成可以再用。"""
        entries, new, changed = dict(self.entries), {}, False
        for fingerprint, reason, photo_id, sha256 in added:
            if fingerprint not in entries or entries[fingerprint][0] not in PERMANENT:
                changed |= fingerprint in self.entries
                entries[fingerprint] = new[fingerprint] = [reason, photo_id, sha256]
        ledger = Ledger(self.key, self.complete, entries, self.others, self.limited)
        ledger.size = self.size  # 寫入成功才會更新
        if self._text is not None and not changed:
            ledger._text = ", ".join(filter(None, (self._text, encode_records(new)[1:-1])))
        return ledger

    def with_others(self, others: Others) -> "Ledger":
        """加入別份歷史紀錄的永久停用；金鑰和這一份相同的直接併入。"""
        own = others.get(self.encoded_key(), {})
        ledger = self.with_entries((fingerprint, *entry) for fingerprint, entry in own.items()) if own else self.with_entries(())
        ledger.others = merge_others(self.others, {key: entries for key, entries in others.items() if key != self.encoded_key()})
        return ledger

    def encode(self) -> bytes:
        head = json.dumps({"format": file_format(self.limited), "key": self.encoded_key(), "limited": self.limited,
                           **({"others": self.others} if self.others else {})})
        complete = "true " if self.complete else "false"  # 長度相同：剛好寫滿時，仍然能註明不完整
        if self._text is None:
            self._text = encode_records(self.entries)[1:-1]
        return f'{head[:-1]}, "complete": {complete}, "entries": {{{self._text}}}}}'.encode("ascii")

    def as_incomplete(self) -> "Ledger":
        """舊紀錄都留著，只註明不能保證記得所有用過的取件碼。之後不會自己變回完整。"""
        return Ledger(self.key, False, self.entries, self.others, self.limited)

    def as_complete(self) -> "Ledger":
        """只用在 admin 確認是第一次升級：之前沒有這份紀錄，不是遺失。"""
        return Ledger(self.key, True, self.entries, self.others, self.limited)

    def with_limited(self, limited: Optional[bool]) -> "Ledger":
        return Ledger(self.key, self.complete, self.entries, self.others, limited)

    def full(self) -> bool:
        return self.size + config.PICKUP_LEDGER_ENTRY_BYTES > config.PICKUP_LEDGER_MAX_BYTES

    def used_ratio(self) -> float:
        return self.size / config.PICKUP_LEDGER_MAX_BYTES


def encode_records(records: Dict[str, Any]) -> str:
    """分批轉成 JSON：一次轉完 20,000 張的資料時，事件迴圈會有幾十毫秒完全不能執行。"""
    items = list(records.items())
    parts = [json.dumps(dict(items[start:start + 500]), ensure_ascii=False)[1:-1] for start in range(0, len(items), 500)]
    return "{" + ", ".join(parts) + "}"


def _valid_entry(value: Any) -> bool:
    return (
        isinstance(value, list) and len(value) == 3 and value[0] in _REASONS
        and all(item is None or isinstance(item, str) for item in value[1:])
    )


def read_ledger() -> Optional[Ledger]:
    raw = private_dir.read_file(config.PICKUP_LEDGER_FILE_NAME, _LEDGER_LABEL, config.PICKUP_LEDGER_MAX_BYTES)
    if raw is None:
        return None
    try:
        data = _parse(raw)
        key, entries = base64.b64decode(data["key"], validate=True), data["entries"]
        if len(key) != hashlib.sha256().digest_size or type(data["complete"]) is not bool \
                or not isinstance(entries, dict) or not all(map(_valid_entry, entries.values())):
            raise ValueError("內容不正確")
        ledger = Ledger(key, data["complete"], entries, check_others(data.get("others", {})), read_limited(data))
        ledger.size = len(raw)
        return ledger
    except (ValueError, KeyError, TypeError, binascii.Error, RecursionError) as exc:
        raise DamagedError(f"{_LEDGER_LABEL}已損壞") from exc


def write_ledger(ledger: Ledger) -> None:
    content = ledger.encode()
    if len(content) > config.PICKUP_LEDGER_MAX_BYTES:
        raise LedgerFullError("歷史取件碼紀錄已滿")
    private_dir.replace_file(config.PICKUP_LEDGER_FILE_NAME, content, _LEDGER_LABEL)
    ledger.size = len(content)
