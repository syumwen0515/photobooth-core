"""照片收件、發布與取件授權變更，和還原備份、系統重置互斥。

這些工作把寫檔交給執行緒，不會被「等請求結束」算到（相機收件根本不是請求）。所以每一件都在 working() 裡面做：
還原與重置先用 close() 不再讓新的工作開始，並等進行中的全部做完，逾時就不開始；結束後呼叫 reopen()。

只在事件迴圈使用，不需要鎖。照片檔案不受影響：等待期間到達的照片留在資料夾，結束後再處理。
"""

import asyncio
import contextlib
import time
from typing import AsyncIterator

from app import config

_active = 0
_closed = False
_generation = 0  # 還原與重置的次數


def generation() -> int:
    """跨過還原或重置的工作，同一個檔名可能已經是另一張照片；開始時記下，之後不同就要重新判斷。"""
    return _generation


def closed() -> bool:
    return _closed


@contextlib.asynccontextmanager
async def working() -> AsyncIterator[None]:
    """進行一件會改變照片紀錄或取件授權的工作。"""
    global _active
    while closed():
        await asyncio.sleep(config.INTAKE_GATE_POLL_SECONDS)
    _active += 1  # 和上面的檢查之間沒有 await，不會有別人插進來
    try:
        yield
    finally:
        _active -= 1


async def close(timeout: float) -> bool:
    """不再開始新的工作，並等進行中的做完；回傳是否已經沒有進行中的工作。

    還原要在進行中的請求都結束之後才呼叫，否則請求在等這裡、還原在等請求。
    """
    global _closed
    _closed = True
    deadline = time.monotonic() + timeout
    while _active and time.monotonic() < deadline:
        await asyncio.sleep(config.INTAKE_GATE_POLL_SECONDS)
    return not _active


def reopen() -> None:
    global _closed, _generation
    _closed = False
    _generation += 1
