"""設定檔的讀寫：寫入時整份替換，內容損壞的檔案不會被預設值蓋掉。"""

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

WINDOWS = os.name == "nt"
_BUSY_ERRORS = (5, 32)  # ERROR_ACCESS_DENIED、ERROR_SHARING_VIOLATION
_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2)  # 替換失敗後，每次重試之前等待的秒數
_RETRY_LIMIT_SECONDS = 0.5
_caller = threading.local()

DAMAGED_DIR_NAME = "damaged"  # 損壞的原檔保留在設定檔旁邊的這個資料夾；不進備份（可能含憑證片段）
_damaged: Dict[Path, bool] = {}  # 內容損壞的設定檔 → 原檔是否已經移到 DAMAGED_DIR_NAME
_damaged_lock = threading.Lock()


def read_json(path: Path, valid: Callable[[Any], bool], intact: Callable[[bytes, Any], bool] = lambda raw, data: True) -> Optional[Any]:
    """讀取設定檔；檔案不存在或內容損壞時回傳 None，由呼叫端使用預設值。intact 另外核對原始內容。

    損壞的檔案先留在原地，後台總覽會提醒；之後儲存同一份設定時，atomic_write_* 會先把原檔移到
    damaged/ 再寫入。讀取失敗（權限、磁碟錯誤）不是損壞，拋出 OSError。
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        _forget_damaged(path)
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        if not valid(data) or not intact(raw, data):
            raise ValueError("內容格式不正確")
    except (ValueError, RecursionError) as exc:
        with _damaged_lock:
            newly_found = _damaged.get(path) is not False
            _damaged[path] = False
        if newly_found:
            logger.error("設定檔 %s 已損壞（原檔會保留）: %s", path.name, exc)
        return None
    _forget_damaged(path)
    return data


def _forget_damaged(path: Path) -> None:
    with _damaged_lock:
        _damaged.pop(path, None)


def damaged_files() -> List[str]:
    """目前內容損壞、正在使用預設值的設定檔名稱。"""
    with _damaged_lock:
        return sorted(path.name for path, kept in _damaged.items() if kept or path.exists())


def clear_damaged() -> None:
    """設定檔被還原取代後呼叫，重新讀取時再判斷。"""
    with _damaged_lock:
        _damaged.clear()


def set_damaged_aside(path: Path, *, keep_warning: bool = False) -> None:
    """已知損壞的檔案要被覆寫前，先把原檔移到 damaged/。移不走就拋出 OSError，不覆寫。"""
    with _damaged_lock:
        if _damaged.get(path) is not False:
            return
    if path.exists():
        folder = path.parent / DAMAGED_DIR_NAME
        folder.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        target = folder / f"{path.stem}-{stamp}{path.suffix}"
        os.replace(path, target)
        logger.warning("損壞的設定檔已保留為 %s/%s", DAMAGED_DIR_NAME, target.name)
    with _damaged_lock:
        if keep_warning:
            _damaged[path] = True
        else:
            _damaged.pop(path, None)


def sync_dir(directory: Path) -> None:
    """把資料夾裡的新增、改名與刪除寫進磁碟，斷電後才不會消失。Windows 不能開啟資料夾，由檔案系統自行記錄。"""
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def caller_retries() -> Iterator[None]:
    """在這裡面寫入時 replace() 不重試：呼叫端自己會重試，兩層的次數與等待才不會相乘。只影響目前的執行緒。"""
    _caller.retries = True
    try:
        yield
    finally:
        _caller.retries = False


def replace(source: Path | str, target: Path | str, dir_fd: Optional[int] = None) -> None:
    """os.replace。Windows 拒絕存取或檔案使用中時再試幾次，仍然失敗就拋出最後一次的錯誤。

    只重試替換這一步，內容已經寫好，不會重新執行呼叫端的判斷。呼叫端可能拿著鎖，所以等待的總時間有上限。
    權限真的不對時也是同樣的錯誤代碼，無法分辨，只會晚一點失敗。
    """
    started = time.monotonic()
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            if dir_fd is None:
                os.replace(source, target)
            else:
                os.replace(source, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError as exc:
            code = getattr(exc, "winerror", None) if WINDOWS else None
            if code not in _BUSY_ERRORS or getattr(_caller, "retries", False):
                raise
            delay = _RETRY_DELAYS[attempt] if attempt < len(_RETRY_DELAYS) else None
            if delay is None or time.monotonic() - started + delay > _RETRY_LIMIT_SECONDS:
                logger.warning("替換檔案失敗，已重試 %d 次（Windows 錯誤 %d）", attempt, code)
                raise
            time.sleep(delay)
        else:
            if attempt:
                logger.warning("替換檔案在第 %d 次重試後成功", attempt)
            return


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        set_damaged_aside(path)
        replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        set_damaged_aside(path)
        replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def atomic_write_json(path: Path, value: Any, *, indent: int | None = 2, end: str = "") -> None:
    atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=indent) + end,
    )
