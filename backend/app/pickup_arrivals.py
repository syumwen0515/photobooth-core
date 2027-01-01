"""照片出現在主機之後、發出取件碼之前的到達紀錄：當時屬於哪一個場次。發碼失敗再試，或服務重新啟動時，仍然照到達當時判斷。

用過期限的主機另外保存在受保護資料夾（pickup-arrivals.json）；沒有用過的只留在記憶體，不多寫任何檔案。
檔名會重複使用，所以同時記下檔案資訊：完全相同才是同一個檔案，紀錄才算數。檔案時間只用來比對有沒有改變，不用來判斷場次。
"""

import json
import logging
import threading
from typing import Dict, Iterable, NamedTuple, Optional

from app import config, private_dir
from app.pickup_data import FileInfo

logger = logging.getLogger(__name__)

_LABEL = "照片的到達紀錄"
_FORMAT = 1


class Arrival(NamedTuple):
    """照片到達當時的情況。"""
    session_id: str  # 無法確認時是空字串
    late: bool       # 到達時已經確定超過期限：處理期間延長了場次，也不會自動開放
    at: int          # 到達的時間


class Waiting(NamedTuple):
    """還沒有取件碼的檔案。"""
    arrival: Arrival
    info: FileInfo  # 記下當時的檔案資訊；None 代表不能確認之後看到的是不是同一個檔案

    def same_file(self, info: FileInfo) -> bool:
        return info is not None and self.info == info


_waiting: Dict[str, Waiting] = {}  # 檔名 → 到達紀錄
_lock = threading.Lock()     # 只保護 _waiting，很快就放開：改名在事件迴圈裡進行
_writing = threading.Lock()  # 一次只寫一份，內容由後寫的為準
_saved: Optional[bytes] = None  # 這次執行期間最後寫入的內容
_unsaved = False


def find(filename: str) -> Optional[Waiting]:
    return _waiting.get(filename)


def waiting() -> Dict[str, Waiting]:
    with _lock:
        return dict(_waiting)


def note(filename: str, arrival: Arrival, info: FileInfo, *, save: bool) -> None:
    """記下一個檔案。save 時寫入磁碟；寫不進去不影響收件，重新啟動後找不到紀錄的照片會先暫停。"""
    with _lock:
        _waiting[filename] = Waiting(arrival, info)
    if save:
        with _writing:
            _write()


def _write() -> None:
    global _saved, _unsaved
    entries = {name: entry for name, entry in waiting().items() if (config.INCOMING_DIR / name).exists()}
    content = json.dumps({"format": _FORMAT, "files": {name: [*entry.arrival, entry.info] for name, entry in entries.items()}},
                         ensure_ascii=False).encode()
    if content == _saved:
        return
    try:
        private_dir.replace_file(config.PICKUP_ARRIVALS_FILE_NAME, content, _LABEL)
    except private_dir.PrivateDirError as exc:
        if not _unsaved:
            logger.error("✗ %s無法保存：%s。現在重新啟動服務時，處理中的照片會先暫停取件", _LABEL, exc)
        _saved, _unsaved = None, True
        return
    _saved, _unsaved = content, False


def renamed(old: str, before: FileInfo, new: str, after: FileInfo) -> None:
    """程式自己改了檔名：紀錄跟著檔案。before、after 是改名前後的檔案資訊；改名本身只會更新改變時間。"""
    with _lock:
        entry = _waiting.pop(old, None)
        if entry:
            same = entry.same_file(before) and after is not None and before is not None and before[:2] == after[:2]
            _waiting[new] = Waiting(entry.arrival, after if same else None)


def forget(filenames: Iterable[str]) -> None:
    """已經有取件碼，或檔案不會再處理。磁碟上的下次寫入時一起移除：留著也不會套用到別的檔案。"""
    with _lock:
        for name in filenames:
            _waiting.pop(name, None)


def load() -> None:
    """服務啟動後、處理現有照片之前呼叫。遺失或損壞時當成沒有紀錄。"""
    global _saved
    with _lock:
        if _waiting:
            return  # 還原備份時服務沒有停止，記憶體裡的才是最新的
        _saved = None
        try:
            raw = private_dir.read_file(config.PICKUP_ARRIVALS_FILE_NAME, _LABEL, config.PICKUP_ARRIVALS_MAX_BYTES) if private_dir.exists() else None
            if raw is not None:
                _waiting.update(_parse(raw))
        except (private_dir.PrivateDirError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            logger.warning("⚠ %s不能使用，沒有處理完的照片會先暫停取件：%s", _LABEL, type(exc).__name__)


def _parse(raw: bytes) -> Dict[str, Waiting]:
    data = json.loads(raw)
    if data["format"] != _FORMAT:
        raise ValueError("格式不同")
    files = {}
    for name, (session_id, late, at, info) in data["files"].items():
        if type(session_id) is not str or type(late) is not bool or type(at) is not int:
            raise ValueError("內容不正確")
        if info is not None and (len(info) != 3 or any(type(value) is not int for value in info)):
            raise ValueError("內容不正確")
        files[name] = Waiting(Arrival(session_id, late, at), tuple(info) if info else None)
    return files
