import time
import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable, FrozenSet, Optional, Set

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileCreatedEvent, FileMovedEvent

from app.config import (
    SUPPORTED_IMAGE_FORMATS,
    UNSUPPORTED_MEDIA_FORMATS,
    WATCHER_STABILITY_INTERVAL,
    WATCHER_STABILITY_CHECKS,
    WATCHER_STABILITY_TIMEOUT,
)

logger = logging.getLogger(__name__)

_receiving: Set[str] = set()  # 已經出現在照片資料夾、還沒處理完的檔案；只在事件迴圈裡改變


def receiving() -> FrozenSet[str]:
    """已經到達主機、還在等寫入完成或發碼的檔案。相機、FTP 與後製軟體裡還沒送到的無從得知。"""
    return frozenset(_receiving)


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
    """監聽 incoming 資料夾，新照片寫入完成後交給 on_photo 處理。"""

    def __init__(
        self, on_photo: Callable[[str], Awaitable[None]], loop: asyncio.AbstractEventLoop,
        on_unsupported: Optional[Callable[[str], Awaitable[None]]] = None,
    ):
        self.on_photo = on_photo
        self.loop = loop
        self.on_unsupported = on_unsupported

    def on_created(self, event: FileCreatedEvent) -> None:
        if not event.is_directory:
            self._handle_new_file(Path(event.src_path))

    def on_moved(self, event: FileMovedEvent) -> None:
        """相機或同步軟體常先寫暫存檔（例如 .tmp）再改名成 .jpg，只有改名事件會帶最後的檔名。"""
        if not event.is_directory:
            self._handle_new_file(Path(event.dest_path))

    def _handle_new_file(self, filepath: Path) -> None:
        filename = filepath.name
        if self.on_unsupported and filepath.suffix.lower() in UNSUPPORTED_MEDIA_FORMATS:
            logger.warning(f"⚠ 相機資料夾出現不支援的檔案: {filename}")
            asyncio.run_coroutine_threadsafe(self.on_unsupported(filename), self.loop)
            return
        if not filename.lower().endswith(SUPPORTED_IMAGE_FORMATS):
            return

        logger.info(f"📸 偵測到新照片: {filename}")

        asyncio.run_coroutine_threadsafe(
            self._process_when_stable(filepath),
            self.loop,
        )

    async def _process_when_stable(self, filepath: Path) -> None:
        _receiving.add(filepath.name)
        try:
            if not await _wait_for_stable_file(filepath):
                logger.warning(f"照片檔案未完成寫入或已消失，略過推播: {filepath.name}")
                return
            await self.on_photo(filepath.name)
        except Exception as e:
            logger.error(f"新照片處理失敗: {filepath.name}: {e}")
        finally:
            _receiving.discard(filepath.name)


def start_watcher(
    incoming_dir: str | Path,
    on_photo: Callable[[str], Awaitable[None]],
    loop: asyncio.AbstractEventLoop,
    on_unsupported: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Observer:
    """
    啟動資料夾監聽服務。

    Args:
        incoming_dir: 相片來源資料夾
        on_photo: async callable (filename)，照片寫入完成後呼叫
        loop: FastAPI 的 asyncio event loop
        on_unsupported: async callable (filename)，出現看得出是照片但不能使用的檔案時呼叫
    """
    incoming_dir = Path(incoming_dir)
    event_handler = PhotoHandler(on_photo, loop, on_unsupported)
    observer = Observer()
    observer.schedule(event_handler, path=str(incoming_dir), recursive=False)
    observer.start()
    logger.info(f"📡 資料夾監聽服務已啟動，正在監控: {incoming_dir}")
    return observer
