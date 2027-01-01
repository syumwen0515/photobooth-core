"""設定檔的讀寫：寫入時整份替換，內容損壞的檔案不會被預設值蓋掉。"""

import json
import logging
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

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
        os.replace(temporary_path, path)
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
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def atomic_write_json(path: Path, value: Any, *, indent: int | None = 2, end: str = "") -> None:
    atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=indent) + end,
    )
