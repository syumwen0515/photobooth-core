import time
import asyncio
import logging
from pathlib import Path
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileCreatedEvent, FileMovedEvent

from app.config import (
    SUPPORTED_IMAGE_FORMATS,
    WATCHER_STABILITY_INTERVAL,
    WATCHER_STABILITY_CHECKS,
    WATCHER_STABILITY_TIMEOUT,
)

logger = logging.getLogger(__name__)


async def _wait_for_stable_file(filepath: Path) -> bool:
    deadline = time.monotonic() + WATCHER_STABILITY_TIMEOUT
    previous_size = None
    stable_checks = 0

    while time.monotonic() < deadline:
        await asyncio.sleep(WATCHER_STABILITY_INTERVAL)
        try:
            current_size = filepath.stat().st_size
        except OSError:
            return False

        if current_size == previous_size:
            stable_checks += 1
            if stable_checks >= WATCHER_STABILITY_CHECKS:
                return True
        else:
            stable_checks = 0
        previous_size = current_size

    return False


class PhotoHandler(FileSystemEventHandler):
    """監聽 incoming 資料夾，偵測到新照片時產生取件碼並透過 WebSocket 通知前端。"""

    def __init__(self, announce, loop: asyncio.AbstractEventLoop, code_assigner=None, on_ready=None):
        self.announce = announce  # async callable: (filename, code) -> 是否真的通知（重複時略過）
        self.loop = loop
        self.code_assigner = code_assigner  # callable: filename -> code str
        self.on_ready = on_ready  # callable: filename -> None（檔案寫入完成後）

    def on_created(self, event: FileCreatedEvent) -> None:
        if not event.is_directory:
            self._handle_new_file(Path(event.src_path))

    def on_moved(self, event: FileMovedEvent) -> None:
        """相機或同步軟體常先寫暫存檔（例如 .tmp）再改名成 .jpg，只有改名事件會帶最後的檔名。"""
        if not event.is_directory:
            self._handle_new_file(Path(event.dest_path))

    def _handle_new_file(self, filepath: Path) -> None:
        filename = filepath.name
        if not filename.lower().endswith(SUPPORTED_IMAGE_FORMATS):
            return

        logger.info(f"📸 偵測到新照片: {filename}")

        asyncio.run_coroutine_threadsafe(
            self._delayed_broadcast(str(filepath)),
            self.loop,
        )

    async def _delayed_broadcast(self, filename: str) -> None:
        filepath = Path(filename)
        if not await _wait_for_stable_file(filepath):
            logger.warning(f"照片檔案未完成寫入或已消失，略過推播: {filepath.name}")
            return
        if self.on_ready:
            self.on_ready(filepath.name)
        try:
            code = self.code_assigner(filepath.name) if self.code_assigner else None
            # 取件碼等於照片的下載權限，不寫進日誌
            if await self.announce(filepath.name, code) and code:
                logger.info(f"🎫 取件碼已指派: {filepath.name}")
        except Exception as e:
            logger.error(f"WebSocket 廣播失敗: {e}")


def start_watcher(
    incoming_dir: str | Path,
    announce,
    loop: asyncio.AbstractEventLoop,
    code_assigner=None,
    on_ready=None,
) -> Observer:
    """
    啟動資料夾監聽服務。

    Args:
        incoming_dir: 相片來源資料夾
        announce: async callable (filename, code)，通知後台有新照片
        loop: FastAPI 的 asyncio event loop
    """
    incoming_dir = Path(incoming_dir)
    event_handler = PhotoHandler(announce, loop, code_assigner=code_assigner, on_ready=on_ready)
    observer = Observer()
    observer.schedule(event_handler, path=str(incoming_dir), recursive=False)
    observer.start()
    logger.info(f"📡 資料夾監聽服務已啟動，正在監控: {incoming_dir}")
    return observer
