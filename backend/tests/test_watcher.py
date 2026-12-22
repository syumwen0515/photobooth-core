import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from watchdog.events import DirMovedEvent, FileMovedEvent

from app import watcher


class WatcherFileStabilityTests(unittest.TestCase):
    def test_handler_broadcasts_stable_photo_by_filename(self):
        messages = []

        async def announce(filename, code):
            messages.append((filename, code))
            return True

        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "photo.jpg"
            photo.write_bytes(b"complete")

            async def exercise():
                handler = watcher.PhotoHandler(
                    announce,
                    asyncio.get_running_loop(),
                    code_assigner=lambda filename: f"code-for-{filename}",
                )
                await handler._delayed_broadcast(str(photo))

            with patch.object(watcher, "WATCHER_STABILITY_INTERVAL", 0.01), \
                 patch.object(watcher, "WATCHER_STABILITY_CHECKS", 1), \
                 patch.object(watcher, "WATCHER_STABILITY_TIMEOUT", 0.5):
                asyncio.run(exercise())

        self.assertEqual(messages, [("photo.jpg", "code-for-photo.jpg")])

    def test_renamed_temporary_file_is_handled_like_a_new_photo(self):
        handled = []
        handler = watcher.PhotoHandler(None, None)
        handler._handle_new_file = lambda path: handled.append(path.name)
        handler.on_moved(FileMovedEvent("/incoming/IMG_1.tmp", "/incoming/IMG_1.jpg"))
        handler.on_moved(DirMovedEvent("/incoming/a", "/incoming/b.jpg"))
        self.assertEqual(handled, ["IMG_1.jpg"])

    def test_waits_until_file_size_stops_changing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            photo = Path(temp_dir) / "photo.jpg"
            photo.write_bytes(b"first")

            async def write_remaining_data():
                await asyncio.sleep(0.075)
                photo.write_bytes(b"first-and-final")

            async def exercise():
                writer = asyncio.create_task(write_remaining_data())
                # perf_counter：Windows 上 monotonic 解析度約 15.6 ms，量不準短間隔
                started = time.perf_counter()
                stable = await watcher._wait_for_stable_file(photo)
                elapsed = time.perf_counter() - started
                writer_finished_first = writer.done()
                await writer
                return stable, elapsed, writer_finished_first

            # 間隔遠大於 Windows 計時器解析度；寫入落在第一、二次檢查之間
            with patch.object(watcher, "WATCHER_STABILITY_INTERVAL", 0.05), \
                 patch.object(watcher, "WATCHER_STABILITY_CHECKS", 2), \
                 patch.object(watcher, "WATCHER_STABILITY_TIMEOUT", 2.0):
                stable, elapsed, writer_finished_first = asyncio.run(exercise())

        self.assertTrue(stable)
        self.assertTrue(writer_finished_first)
        # 至少要在寫入後再連續兩次大小不變（3 次檢查）
        self.assertGreaterEqual(elapsed, 0.12)

    def test_missing_file_is_not_reported_as_stable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            missing_photo = Path(temp_dir) / "missing.jpg"
            with patch.object(watcher, "WATCHER_STABILITY_INTERVAL", 0.01), \
                 patch.object(watcher, "WATCHER_STABILITY_CHECKS", 2), \
                 patch.object(watcher, "WATCHER_STABILITY_TIMEOUT", 0.5):
                stable = asyncio.run(watcher._wait_for_stable_file(missing_photo))

        self.assertFalse(stable)


if __name__ == "__main__":
    unittest.main()