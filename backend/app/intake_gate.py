"""照片收件、發布與取件授權變更，和還原備份、系統重置互斥。

這些工作把寫檔交給執行緒，不會被「等請求結束」算到（相機收件根本不是請求）。所以每一件都在 working() 裡面做：
還原或重置已經開始時先等它結束；還原與重置則用 drained() 等進行中的全部做完，逾時就不開始。

只在事件迴圈使用，不需要鎖。照片檔案不受影響：等待期間到達的照片留在資料夾，結束後再處理。
"""

import asyncio
import contextlib
import time
from typing import AsyncIterator

from app import app_state, config

_active = 0


def closed() -> bool:
    return app_state.maintenance_active or app_state.reset_active


@contextlib.asynccontextmanager
async def working() -> AsyncIterator[bool]:
    """進行一件會改變照片紀錄或取件授權的工作；回傳是否等過還原或重置（照片可能已經不在）。"""
    global _active
    waited = False
    while closed():
        waited = True
        await asyncio.sleep(config.INTAKE_GATE_POLL_SECONDS)
    _active += 1  # 和上面的檢查之間沒有 await，不會有別人插進來
    try:
        yield waited
    finally:
        _active -= 1


async def drained(timeout: float) -> bool:
    """先把 maintenance_active 或 reset_active 設為 True 再呼叫；回傳是否已經沒有進行中的工作。"""
    deadline = time.monotonic() + timeout
    while _active and time.monotonic() < deadline:
        await asyncio.sleep(config.INTAKE_GATE_POLL_SECONDS)
    return not _active
