"""
只會往後增加、依大小輪替的紀錄檔（系統日誌、操作紀錄）的增量讀取。

後台每 5 秒更新一次日誌；全部重讀在檔案都滿時要好幾秒，所以記住每個檔案讀到哪裡，
之後只讀新增的部分。輪替只是改名，內容不變，改名後的檔案沿用已讀的結果。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, ContextManager, Dict, Generic, Iterable, List, Optional, Tuple, TypeVar

T = TypeVar("T")
_FINGERPRINT_BYTES = 256


class _Segment(Generic[T]):
    __slots__ = ("offset", "head", "tail", "items")

    def __init__(self) -> None:
        self.offset = 0
        self.head = b""
        self.tail = b""
        self.items: List[T] = []


class AppendOnlyFiles(Generic[T]):
    """parse(chunk, items) 把新增的完整行（bytes，結尾是換行）解析後加進 items。

    呼叫 items() 與使用回傳的內容時都要持有 lock。
    """

    def __init__(self, parse: Callable[[bytes, List[T]], None]):
        self._parse = parse
        self._segments: Dict[int, _Segment[T]] = {}
        self._used_at = 0.0
        self.lock = threading.RLock()

    def _read_new(self, path: Path, seen: Dict[int, _Segment[T]]) -> Optional[Tuple[_Segment[T], bytes]]:
        """讀出一個檔案新增的完整行；同一個檔案（輪替途中換了名字）遇到第二次時回傳 None。"""
        with path.open("rb") as fh:
            info = os.fstat(fh.fileno())
            key = info.st_ino or -len(seen) - 1  # 少數檔案系統沒有檔案編號：每次都重新讀取
            if key in seen:
                return None
            segment = self._segments.get(key)
            if segment is None or not self._same_file(fh, info.st_size, segment):
                segment = _Segment()
            seen[key] = segment
            fh.seek(segment.offset)
            chunk = fh.read(info.st_size - segment.offset)
        chunk = chunk[:chunk.rfind(b"\n") + 1]  # 還沒寫完的最後一行留到下次
        if chunk:
            missing = _FINGERPRINT_BYTES - len(segment.head)
            segment.head += chunk[:missing]
            segment.tail = (segment.tail + chunk[-_FINGERPRINT_BYTES:])[-_FINGERPRINT_BYTES:]
            segment.offset += len(chunk)
        return segment, chunk

    @staticmethod
    def _same_file(fh, size: int, segment: _Segment[T]) -> bool:
        """檔案編號可能被新檔案重複使用，或內容被整個換掉：比對已讀範圍的開頭與結尾。"""
        if size < segment.offset:
            return False
        if fh.read(len(segment.head)) != segment.head:
            return False
        fh.seek(segment.offset - len(segment.tail))
        return fh.read(len(segment.tail)) == segment.tail

    def items(self, list_files: Callable[[], Iterable[Path]], write_lock: ContextManager[Any]) -> List[List[T]]:
        """依 list_files() 的順序回傳每個檔案的內容；已不存在的檔案不再保留。

        只有讀檔時持有 write_lock（避免途中輪替），解析時不擋寫入。
        """
        seen: Dict[int, _Segment[T]] = {}
        updates = []
        with write_lock:
            for path in list_files():
                try:
                    update = self._read_new(path, seen)
                except OSError:
                    continue
                if update is not None:
                    updates.append(update)
        for segment, chunk in updates:
            if chunk:
                self._parse(chunk, segment.items)
        self._segments = seen
        self._used_at = time.monotonic()
        return [segment.items for segment, _ in updates]

    def release_idle(self, seconds: float) -> None:
        """一段時間沒有人查看就釋放記憶體，下次查看時重新讀取。"""
        with self.lock:
            if self._segments and time.monotonic() - self._used_at >= seconds:
                self._segments = {}
