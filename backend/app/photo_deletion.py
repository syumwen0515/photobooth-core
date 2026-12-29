"""後台刪除照片：先在提交點確認權限與數量並登記，再到背景執行緒刪除檔案。

刪除檔案的時間和張數、磁碟速度成正比，不能在事件迴圈或持有撤銷鎖時進行，否則客人與其他後台都要等它。
所以分成兩步：

1. reserve()：放在 web.sensitive_change() 裡面，只讀資料夾內容並登記要刪除的照片，全部接受或全部拒絕。
   登入在這之前被撤銷就不會刪除；登記之後才登出，這一次仍會做完（和備份、還原相同）。
2. carry_out()：刪除檔案與縮圖在執行緒裡，取件碼、統計等記憶體資料回到事件迴圈更新。

登記中的照片視為已經不在：同時送出的刪除不會重複計算，也不會各自以為還有別的照片留著。
子帳號的張數以 user_id 計算，和登入、裝置、IP 無關；只存在記憶體，服務重新啟動後重新計算。
"""

import asyncio
import functools
import os
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from app import auth, config, intake_gate, photo_library, pickup_codes


class DeletionRefused(RuntimeError):
    """超過子帳號的限制，沒有刪除任何照片；訊息可直接顯示。"""


class _Entry:
    """某一次刪除計入的張數；完成後改成實際刪除的張數。"""

    def __init__(self, at: float, count: int) -> None:
        self.at, self.count = at, count


class Deletion:
    """已核准的一次刪除；一定要交給 carry_out()，否則這些照片會一直視為刪除中。"""

    def __init__(self, names: List[str], entry: Optional[_Entry]) -> None:
        self.names, self.entry = names, entry


_lock = threading.Lock()
_reserved: Set[str] = set()              # 已核准、還沒刪完的照片
_active = 0
_recent: Dict[str, List[_Entry]] = {}    # user_id → 期間內的刪除
_running: Set["asyncio.Task"] = set()    # 保留參照，執行到一半不會被回收


def in_progress() -> bool:
    return _active > 0


def _deleted_recently(user_id: str) -> int:
    since = time.monotonic() - config.STAFF_DELETE_WINDOW_SECONDS
    kept = [entry for entry in _recent.get(user_id, []) if entry.at > since]
    if kept:
        _recent[user_id] = kept
    else:
        _recent.pop(user_id, None)
    return sum(entry.count for entry in kept)


def _is_photo(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in config.SUPPORTED_IMAGE_FORMATS


def _plan(identity: auth.Identity, wanted: Iterable[str]) -> List[str]:
    """這次實際會刪除的照片（不存在或別人正在刪除的略過）；違反子帳號限制時拋出 DeletionRefused。"""
    with os.scandir(config.INCOMING_DIR) as entries:
        present = {entry.name for entry in entries if entry.is_file()} - _reserved  # 資料夾不算照片
    names = [name for name in dict.fromkeys(wanted) if name in present]
    if not names or identity.username == config.SUPER_ADMIN_USERNAME:
        return names
    used, limit = _deleted_recently(identity.user_id), config.STAFF_DELETE_LIMIT
    if used + len(names) > limit:
        raise DeletionRefused(
            f"子帳號 {config.STAFF_DELETE_WINDOW_SECONDS // 60} 分鐘內最多刪除 {limit} 張照片，"
            f"目前已刪除 {used} 張，還能刪除 {max(0, limit - used)} 張；這次沒有刪除任何照片。需要刪除更多請由 admin 操作"
        )
    if any(map(_is_photo, names)) and not any(map(_is_photo, present.difference(names))):
        raise DeletionRefused("子帳號不能刪除最後一張照片；這次沒有刪除任何照片。需要全部刪除請由 admin 操作")
    return names


def check(identity: auth.Identity, wanted: Iterable[str]) -> None:
    """再次驗證之前先檢查，免得用掉驗證碼才說不能執行；真正的判斷在 reserve()。"""
    with _lock:
        _plan(identity, wanted)


def reserve(identity: auth.Identity, wanted: Iterable[str]) -> Deletion:
    """確認並登記要刪除的照片。放在 web.sensitive_change() 裡面呼叫；超過限制時一張都不登記。"""
    global _active
    with _lock:
        names = _plan(identity, wanted)
        entry = None
        if names and identity.username != config.SUPER_ADMIN_USERNAME:
            entry = _Entry(time.monotonic(), len(names))
            _recent.setdefault(identity.user_id, []).append(entry)
        _reserved.update(names)
        _active += 1
        return Deletion(names, entry)


def _release(deletion: Deletion, deleted: int) -> None:
    global _active
    with _lock:
        _reserved.difference_update(deletion.names)
        _active -= 1
        if deletion.entry:
            deletion.entry.count = deleted


def _delete_files(names: List[str]) -> Tuple[List[str], List[str]]:
    paths: Iterable[Path] = (config.INCOMING_DIR / name for name in names)
    # 登記之後才從資料夾直接刪掉的略過
    return photo_library.delete_photos((path for path in paths if path.exists()), forget=False)


async def _carry_out(deletion: Deletion) -> Tuple[List[str], List[str]]:
    deleted: List[str] = []
    try:
        async with intake_gate.working():
            loop = asyncio.get_running_loop()
            deleted, failed = await loop.run_in_executor(None, functools.partial(_delete_files, deletion.names))
            try:
                await loop.run_in_executor(None, pickup_codes.forget_codes, deleted)
            finally:  # 取件碼已經停用；沒保存成功時，其他紀錄仍要更新
                photo_library.forget_records(deleted)
        return deleted, failed
    finally:
        _release(deletion, len(deleted))


async def carry_out(deletion: Deletion) -> Tuple[List[str], List[str]]:
    """刪除已登記的照片；回傳 (已刪除檔名, 失敗說明)。請求中途被取消時仍會做完，檔案與取件碼才會一致。"""
    task = asyncio.get_running_loop().create_task(_carry_out(deletion))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return await asyncio.shield(task)
