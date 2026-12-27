"""對外通道的活動模式與正常結束紀錄：內容的格式與查核（何時採用由 tunnels.py 決定）。

安全模式（預設）下，服務異常結束後不自動恢復通道；活動模式在期限內才會。兩種紀錄都放在 tunnel-state.json，
和啟動授權一起寫入、一起刪除，所以手動停止或設定改變時會同時失效。

紀錄帶有查核碼，由啟動授權的指紋、這台主機與受保護資料夾算出來；活動模式還加上 storage。
內容損壞、換了一次啟動授權，或整份資料搬到別台主機時都對不上，一律不採用。這是用來發現弄錯與搬移，
不是用來防止能讀寫受保護資料夾的人。整顆磁碟或虛擬機的複製品和原本的主機無法分辨。
"""

import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional, Tuple

from app import config, private_dir

if os.name == "nt":
    import winreg

_MACHINE_ID_FILES = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))
_MACHINE_ID = re.compile(r"[0-9a-f]{32}")
_NUMBERS = ("opened_at", "expires_at", "seen_at", "left")


class Event(NamedTuple):
    """時間都是 Unix 秒數。seen_at 是最後一次確認的時間：現在比它早，代表時鐘被往回調。

    left 是那個時候還剩幾秒（用不受時鐘影響的方式計算）：重開後剩餘的時間不會比它多。
    """
    opened_at: int
    expires_at: int
    seen_at: int
    left: int
    place: str  # 開啟當時的主機與資料夾；只在記憶體中，寫進紀錄的是查核碼


def _machine_id() -> Optional[str]:
    if os.name == "nt":
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                return str(winreg.QueryValueEx(key, "MachineGuid")[0]).strip() or None
        except OSError:
            return None
    for path in _MACHINE_ID_FILES:
        try:
            text = path.read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            continue
        if _MACHINE_ID.fullmatch(text):
            return text
    return None


def _folder(path: Path) -> list:
    """複製出來的資料夾路徑可以相同，但編號不同。"""
    resolved = path.resolve()
    return [os.path.normcase(resolved), os.stat(resolved).st_ino]


def _place(*folders: Path) -> Optional[str]:
    machine = _machine_id()
    if machine is None:
        return None
    try:
        return json.dumps([machine, *map(_folder, folders)])
    except OSError:
        return None


def installation() -> Optional[str]:
    """這台主機上的這份安裝的代號，不透露路徑：通道程序的紀錄被複製到別份安裝時，不可去結束別人的程序。"""
    current = _place(config.MFA_SECRETS_DIR)
    return hashlib.sha256(current.encode("utf-8")).hexdigest() if current else None


def host() -> Optional[str]:
    """這台主機上的這份安裝；無法辨識時是 None。

    包含放備用紀錄的資料夾（tunnels.py 的 TUNNEL_REVOKED_FILE）：換掉之後就看不到「已經結束」的註記，不能再採用。
    """
    return _place(config.MFA_SECRETS_DIR, config.TUNNEL_REVOKED_FILE.parent)


def place() -> Optional[str]:
    return _place(config.MFA_SECRETS_DIR, config.TUNNEL_REVOKED_FILE.parent, config.STORAGE_DIR)


def _proof(approval: Dict[str, str], purpose: str, *content: Any) -> str:
    text = json.dumps([purpose, approval["salt"], *content])
    return hmac.new(approval["digest"].encode("ascii"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def _matches(value: Any, expected: str) -> bool:
    return isinstance(value, str) and hmac.compare_digest(value.encode("utf-8", "replace"), expected.encode("ascii"))


# ── 正常結束 ────────────────────────────────────────────────

def clean_proof(approval: Dict[str, str]) -> Optional[str]:
    """服務正常關閉時寫入；下次啟動時先從磁碟上清掉才採用，所以只能用一次。"""
    current = host()
    return _proof(approval, "closed", current) if current else None


def ended_cleanly(value: Any, approval: Dict[str, str]) -> bool:
    current = host()
    return current is not None and _matches(value, _proof(approval, "closed", current))


# ── 活動模式 ────────────────────────────────────────────────

def opened(minutes: int, now: float) -> Optional[Event]:
    """從現在起算的新授權；無法辨識主機時不能開啟，因為之後也無法確認紀錄屬於這裡。"""
    current = place()
    return Event(int(now), int(now) + minutes * 60, int(now), minutes * 60, current) if current else None


def problem(event: Event, now: float) -> Optional[str]:
    if now >= event.expires_at:
        return "expired"
    if now < event.seen_at - config.TUNNEL_EVENT_CLOCK_TOLERANCE_SECONDS:
        return "clock"
    return None


def record(event: Event, approval: Dict[str, str]) -> Dict[str, Any]:
    numbers = {name: getattr(event, name) for name in _NUMBERS}
    return {**numbers, "proof": _proof(approval, "event", event.place, numbers)}


def read(value: Any, approval: Dict[str, str], now: float) -> Tuple[Optional[Event], Optional[str]]:
    """回傳 (仍然有效的活動模式, 不採用的原因)；沒有開啟時兩者都是 None。"""
    if value is None:
        return None, None
    current = place()
    if not isinstance(value, dict) or current is None:
        return None, "unconfirmed"
    numbers = {name: value.get(name) for name in _NUMBERS}
    if any(type(item) is not int for item in numbers.values()) or not _matches(
        value.get("proof"), _proof(approval, "event", current, numbers)
    ):
        return None, "unconfirmed"
    event = Event(**numbers, place=current)
    longest = config.TUNNEL_EVENT_MAX_MINUTES * 60
    if not event.opened_at <= event.seen_at <= event.expires_at <= event.opened_at + longest or not 0 <= event.left <= longest:
        return None, "unconfirmed"
    reason = problem(event, now)
    return (None, reason) if reason else (event, None)


def drop_from_record() -> None:
    """指令列還原備份之前，從磁碟上的紀錄拿掉活動模式：服務沒有執行，記憶體裡沒有可以結束的活動模式。

    讀不懂的紀錄不必處理，服務啟動時不會採用。寫不進去時拋出 PrivateDirError，由呼叫端取消還原。
    """
    if not private_dir.exists():
        return
    raw = private_dir.read_file(config.TUNNEL_STATE_FILE_NAME, config.TUNNEL_STATE_LABEL)
    try:
        data = json.loads(raw or b"null")
    except (ValueError, RecursionError):
        return
    if isinstance(data, dict) and data.get("event") is not None:
        content = json.dumps({**data, "event": None}).encode("utf-8")
        private_dir.replace_file(config.TUNNEL_STATE_FILE_NAME, content, config.TUNNEL_STATE_LABEL)
