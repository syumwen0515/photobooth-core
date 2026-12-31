"""主機時間能不能用來判斷取件期限。只有用過限時取件的主機才會啟用；不限期限的取件完全不看這裡。

同時看主機時間，以及從上次確認開始、不受校時影響的計時器推算的時間。相差太多時不知道哪一個正確：
往回時限時取件全部先拒絕，往前時只拒絕因此跨過期限的，兩種都不寫入「已過期」；恢復一致或 admin 確認後才繼續。

最後確認的時間保存在受保護資料夾（pickup-clock.json），重新啟動後時間比它早就看得出來。關機期間過了多久無從得知，
所以晚於最後紀錄的時間只能採信；整台主機回到舊快照時，紀錄也一起回到過去，這裡同樣看不出來。
"""

import json
import logging
import threading
import time
from typing import NamedTuple, Optional, Tuple

from app import config, private_dir
from app.pickup_records import NewerFormatError

logger = logging.getLogger(__name__)

_LABEL = "取件期限的時間紀錄"
_FORMAT = 1
BEHIND, AHEAD = "behind", "ahead"  # 主機時間比推算的早、比推算的晚
REBUILT = "rebuilt"                # 時間紀錄遺失後重建：照常判斷，只提醒 admin 確認時間


class Reading(NamedTuple):
    now: float               # 判斷能不能取件時採用較晚的時間
    certain: float           # 至少已經到了這個時間：只有它超過期限才可以記為過期
    problem: Optional[str]   # BEHIND、AHEAD，或 None 代表可信


class _Base(NamedTuple):
    seen: float              # 最後確認的主機時間
    at: float                # 當時的計時器
    fresh: bool              # 剛載入，還不知道關機多久：seen 只是下限
    doubt: Optional[str]     # 要等 admin 確認的：AHEAD（發現時間往前之後重新啟動）或 REBUILT


_base: Optional[_Base] = None  # None：這台主機沒有用過限時取件
_saved_at: Optional[float] = None  # 上次保存時的計時器
_saved: Optional[Tuple[int, Optional[str]]] = None  # 檔案目前的 (時間, 等待確認的異常)
_unsaved = False
_latest = 0.0  # 這次執行期間判斷過的最晚時間：小幅校時往回時不會跟著倒退，剛剛拒絕的不會又能取件
_latest_lock = threading.Lock()


def _wall() -> float:
    return time.time()


def _timer() -> float:
    """包含睡眠的計時器，喚醒後才不會當成時間往前跳。Windows 的 time.monotonic() 本來就包含睡眠。"""
    return time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic()


def read() -> Reading:
    global _latest
    wall, base = _wall(), _base
    if base is None:
        return Reading(wall, wall, None)
    expected = base.seen + _timer() - base.at
    problem = None
    if wall < expected - config.PICKUP_CLOCK_TOLERANCE_SECONDS:
        problem = BEHIND
    elif base.doubt == AHEAD or not base.fresh and wall > expected + config.PICKUP_CLOCK_TOLERANCE_SECONDS:
        problem = AHEAD
    with _latest_lock:  # 異常時主機時間不算數，但推算的時間仍然到了：恢復正常之後不能比它早
        certain = _latest = max(expected if problem else wall, base.seen, _latest)
    return Reading(max(wall, certain) if problem == AHEAD else certain, certain, problem)


def tick(watching: bool) -> Reading:
    """定期呼叫：時間可信時更新基準，計時器長期的誤差才不會累積成異常。watching：還有沒到期的期限，需要定期保存。"""
    global _base
    reading = read()
    if _base is None:
        return reading
    if reading.problem is None:
        _base = _Base(reading.now, _timer(), False, _base.doubt)
    if _doubt(reading) != (_saved and _saved[1]) or watching and (_saved_at is None or _timer() - _saved_at >= config.PICKUP_CLOCK_SAVE_SECONDS):
        save(reading)
    return reading


def _doubt(reading: Reading) -> Optional[str]:
    return AHEAD if reading.problem == AHEAD else _base.doubt if _base else None


def save(reading: Reading) -> bool:
    """寫入目前至少已經到了的時間；剛寫過同樣的內容時不重複寫。寫不進去時只記錄：判斷仍然照記憶體裡的，下次會再試。"""
    global _unsaved
    if _saved == (int(reading.certain), _doubt(reading)):
        return True
    try:
        _write(reading.certain, _doubt(reading))
    except private_dir.PrivateDirError as exc:
        if not _unsaved:
            logger.error("✗ %s無法保存：%s", _LABEL, exc)
        _unsaved = True
        return False
    _unsaved = False
    return True


def _write(seen: float, doubt: Optional[str]) -> None:
    global _saved_at, _saved
    content = json.dumps({"format": _FORMAT, "seen_at": int(seen), "doubt": doubt}).encode("ascii")
    private_dir.replace_file(config.PICKUP_CLOCK_FILE_NAME, content, _LABEL)
    _saved_at, _saved = _timer(), (int(seen), doubt)


def start() -> None:
    """第一次設定期限之前呼叫：從現在的主機時間開始記錄。寫不進去時拋出 PrivateDirError。"""
    global _base, _latest
    if _base is None:
        now = _wall()
        _write(now, None)
        _base, _latest = _Base(now, _timer(), False, None), now


def offset() -> int:
    """主機時間和計時器的差距：時間正常經過時不變，主機時間被調整時才會變。畫面帶回來，才知道確認的是不是看到的那個時間。"""
    return int(_wall() - _timer())


def same_wall(seen: int) -> Optional[float]:
    """現在的主機時間；看到 seen（offset()）之後又調整過時是 None。"""
    now = _wall()
    return now if abs(now - _timer() - seen) <= config.PICKUP_CLOCK_TOLERANCE_SECONDS else None


def confirm(now: float) -> None:
    """admin 確認主機時間 now（same_wall()）正確。寫不進去時拋出 PrivateDirError，維持原本的判斷。"""
    global _base, _latest
    _write(now, None)
    _base, _latest = _Base(now, _timer(), False, None), now


def used() -> bool:
    """這台主機有時間紀錄，代表用過限時取件；內容損壞也算。"""
    return private_dir.exists() and private_dir.read_file(config.PICKUP_CLOCK_FILE_NAME, _LABEL) is not None


def load(limited: bool, lower_bound: float) -> None:
    """服務啟動與還原後呼叫。limited：授權資料顯示用過限時取件；紀錄不見時，改用資料裡最晚的操作時間當作下限。"""
    global _base, _saved_at, _saved, _unsaved, _latest
    raw = private_dir.read_file(config.PICKUP_CLOCK_FILE_NAME, _LABEL) if private_dir.exists() else None
    _unsaved, _saved_at, _saved = False, None, None
    seen, doubt = _parse(raw) if raw is not None else (None, None)
    if _base is not None and not _base.fresh:
        return  # 還原備份時服務沒有停止：目前的判斷仍然有效，檔案由下一次 tick() 寫回
    if seen is None:
        if raw is None and not limited:
            _base = None
            return
        logger.warning("⚠ %s遺失或損壞，改用授權資料裡最晚的操作時間作為下限。請 admin 確認主機時間", _LABEL)
        seen, doubt = lower_bound, REBUILT
    _base, _latest = _Base(seen, _timer(), True, doubt), seen


def _parse(raw: bytes) -> Tuple[Optional[float], Optional[str]]:
    try:
        data = json.loads(raw)
        if type(data["format"]) is int and data["format"] > _FORMAT:
            raise NewerFormatError(f"{_LABEL}由較新的版本建立，這個版本不能使用")
        if data["format"] != _FORMAT or type(data["seen_at"]) is not int or data["doubt"] not in (None, AHEAD, REBUILT):
            raise ValueError("內容不正確")
        return data["seen_at"], data["doubt"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None, None


def doubt() -> Optional[str]:
    """後台要顯示的警告：BEHIND、AHEAD、REBUILT，或 None。"""
    return read().problem or (_base.doubt if _base else None)


def unsaved() -> bool:
    return _unsaved
