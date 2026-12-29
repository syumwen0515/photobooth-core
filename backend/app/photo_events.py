"""新照片通知：同一張照片只通知後台一次。

後台上傳與客戶自拍由路由立即通知，之後 Watchdog 也會偵測到同一個檔案；
兩邊都經過 PhotoAnnouncer，先到的通知，後到的略過，後台的照片數才不會重複計算。
"""

import time
from typing import Any, Awaitable, Callable, Dict, Optional

from app.config import PHOTO_ANNOUNCE_DEDUP_SECONDS, STATIC_INCOMING_ROUTE, WS_MESSAGE_TYPE_NEW_INCOMING


class PhotoAnnouncer:
    def __init__(self, broadcast: Callable[[Dict[str, Any]], Awaitable[None]],
                 dedup_seconds: float = PHOTO_ANNOUNCE_DEDUP_SECONDS):
        self._broadcast = broadcast
        self._dedup_seconds = dedup_seconds
        self._announced: Dict[str, float] = {}  # filename → 通知時間（monotonic）

    async def announce(self, filename: str, code: Optional[str], state: Optional[Dict[str, Any]] = None) -> bool:
        """通知後台有新照片與它的取件狀態；近期已通知過同一個檔名則略過並回傳 False。"""
        now = time.monotonic()
        self._announced = {
            name: at for name, at in self._announced.items() if now - at < self._dedup_seconds
        }
        if filename in self._announced:
            return False
        self._announced[filename] = now
        await self._broadcast({
            "type": WS_MESSAGE_TYPE_NEW_INCOMING,
            "filename": filename,
            "url": f"{STATIC_INCOMING_ROUTE}/{filename}",
            **(state or {}),
            "code": code,
            "timestamp": time.time(),
        })
        return True

    def forget(self, filename: str) -> None:
        """照片已刪除：之後再出現同名檔案視為新照片。"""
        self._announced.pop(filename, None)

    def clear(self) -> None:
        self._announced.clear()
