"""復原碼與設定授權碼的雜湊計算專用佇列：一次只算一件，避免佔滿 CPU 或一般執行緒，影響拍照與取件。"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

from app import config

T = TypeVar("T")
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mfa-hash")
_slots = threading.BoundedSemaphore(1 + config.MFA_CODE_HASH_MAX_WAITING)


class BusyError(RuntimeError):
    """排隊人數已滿，這次沒有計算，也不計入錯誤次數。"""


async def run(function: Callable[..., T], *args: Any) -> T:
    if not _slots.acquire(blocking=False):
        raise BusyError("目前同時驗證的人太多，請稍後再試")

    def work() -> T:
        try:
            return function(*args)
        finally:
            _slots.release()

    try:
        future = _executor.submit(work)
    except BaseException:
        _slots.release()
        raise
    # shield：使用者中途離線時仍讓計算做完，名額由 work() 釋放
    return await asyncio.shield(asyncio.wrap_future(future))
