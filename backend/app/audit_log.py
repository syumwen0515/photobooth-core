"""
後台「安全 → 操作紀錄」：記錄誰、何時、從哪個 IP 做了哪個後台操作。

- 每筆一行 JSON（JSON Lines），寫在 LOG_DIR（storage 以外）：不進備份、不會被還原覆蓋或系統重置清除，
  所以「重置」「還原」本身也留得下紀錄。
- 不記錄 request body（裡面可能有密碼、Token），只記路由、路徑參數與路由主動補充的說明。
- 依大小輪替，總量有上限；每筆有遞增序號 id，分頁游標用 id，持續寫入時翻頁不重複不遺漏。
"""

from __future__ import annotations

import itertools
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Tuple

from app.append_log import AppendOnlyFiles

RESULTS = ("ok", "denied", "failed")
TEXT_MAX_LENGTH = 200
DETAIL_MAX_ITEMS = 20


def clean_text(value: Any, max_length: int = TEXT_MAX_LENGTH) -> str:
    """紀錄中的字串可能來自請求（例如登入時輸入的帳號）：去掉控制字元並截斷。"""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text if len(text) <= max_length else text[: max_length - 1] + "…"


def clean_detail(detail: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in list((detail or {}).items())[:DETAIL_MAX_ITEMS]:
        if isinstance(value, (list, tuple, set)):
            value = [clean_text(v) for v in list(value)[:DETAIL_MAX_ITEMS]]
        elif isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
            pass
        else:
            value = clean_text(value)
        result[clean_text(key, 40)] = value
    return result


class _Line(NamedTuple):
    """檔案中的一筆紀錄：保留原始內容，要顯示時才解析，避免大量紀錄佔用過多記憶體。"""
    id: int
    actor: str
    raw: bytes

    def entry(self) -> Dict[str, Any]:
        return json.loads(self.raw)


def _parse_lines(chunk: bytes, lines: List[_Line]) -> None:
    for raw in chunk.split(b"\n"):
        try:
            entry = json.loads(raw)
        except ValueError:  # 含空行與無法解碼的內容
            continue
        if isinstance(entry, dict) and isinstance(entry.get("id"), int):
            lines.append(_Line(entry["id"], sys.intern(str(entry.get("actor") or "")), raw))


class AuditLog:
    def __init__(self, directory: Path, filename: str, max_bytes: int, backup_count: int,
                 english_actions: Optional[Mapping[Tuple[str, str], str]] = None):
        self.directory = Path(directory)
        self.path = self.directory / filename
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._english_actions = english_actions or {}  # (方法, 路由) → 英文名稱；讀取時補上，舊紀錄也看得到
        self._lock = threading.Lock()
        self._reader: AppendOnlyFiles[_Line] = AppendOnlyFiles(_parse_lines)
        self._next_id: Optional[int] = None
        self.error: Optional[str] = None

    # ── 檔案 ──
    def files(self) -> List[Path]:
        """由舊到新排列（audit.log.N … audit.log）。"""
        result = []
        for index in range(self.backup_count, 0, -1):
            candidate = self.path.with_name(f"{self.path.name}.{index}")
            if candidate.is_file():
                result.append(candidate)
        if self.path.is_file():
            result.append(self.path)
        return result

    def total_bytes(self) -> int:
        total = 0
        for path in self.files():
            try:
                total += path.stat().st_size
            except OSError:
                pass
        return total

    def _last_id(self) -> int:
        for path in reversed(self.files()):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                try:
                    value = json.loads(line).get("id")
                except (ValueError, AttributeError):
                    continue
                if isinstance(value, int):
                    return value
        return 0

    def _rotate(self) -> None:
        oldest = self.path.with_name(f"{self.path.name}.{self.backup_count}")
        if oldest.exists():
            oldest.unlink()
        for index in range(self.backup_count - 1, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{index}")
            if src.exists():
                os.replace(src, self.path.with_name(f"{self.path.name}.{index + 1}"))
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))

    # ── 寫入 ──
    def record(self, *, actor: str, ip: str, method: str, path: str, route: str, action: str,
               status: int, detail: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """寫入一筆紀錄；失敗時只記下錯誤原因，不影響原本的請求。"""
        if status < 400:
            result = "ok"
        elif status in (401, 403, 429):
            result = "denied"
        else:
            result = "failed"
        now = time.time()
        entry: Dict[str, Any] = {
            "ts": round(now, 3),
            "time": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
            "actor": clean_text(actor, 64),
            "ip": clean_text(ip, 64),
            "action": clean_text(action, 80),
            "method": method,
            "path": clean_text(path),
            "route": route,
            "status": int(status),
            "result": result,
            "detail": clean_detail(detail),
        }
        with self._lock:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                if self._next_id is None:
                    self._next_id = self._last_id() + 1
                entry = {"id": self._next_id, **entry}
                line = json.dumps(entry, ensure_ascii=False) + "\n"
                if self.path.exists() and self.path.stat().st_size + len(line.encode("utf-8")) > self.max_bytes:
                    self._rotate()
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                self._next_id += 1
                self.error = None
                return entry
            except OSError as exc:
                self.error = f"無法寫入操作紀錄 {self.path}：{exc}"
                return None

    # ── 讀取 ──
    def _lines(self) -> List[_Line]:
        """由舊到新的所有紀錄；只讀取上次之後新增的內容。"""
        with self._reader.lock:
            return [line for lines in self._reader.items(self.files, self._lock) for line in lines]

    @staticmethod
    def _matches(entry: Dict[str, Any], result: str, needle: str) -> bool:
        if result and entry.get("result") != result:
            return False
        if needle:
            haystack = " ".join(str(entry.get(k, "")) for k in ("actor", "ip", "action", "action_en", "path", "status"))
            haystack += " " + json.dumps(entry.get("detail") or {}, ensure_ascii=False)
            if needle not in haystack.lower():
                return False
        return True

    def _filter(self, lines: Iterable[_Line], actor: str, result: str, query: str) -> Iterator[Dict[str, Any]]:
        needle = query.strip().lower()
        for line in lines:
            if actor and line.actor != actor:
                continue
            entry = line.entry()
            entry["action_en"] = self._english_actions.get((entry.get("method"), entry.get("route")), entry.get("action"))
            if self._matches(entry, result, needle):
                yield entry

    def filtered(self, *, actor: str = "", result: str = "", query: str = "") -> List[Dict[str, Any]]:
        return list(self._filter(self._lines(), actor, result, query))

    def read(self, *, actor: str = "", result: str = "", query: str = "",
             limit: int = 100, before_id: Optional[int] = None) -> Dict[str, Any]:
        """最新的在前；before_id 為目前畫面最舊一筆的 id，回傳比它更早的 limit 筆。"""
        lines = self._lines()
        older = (line for line in reversed(lines) if before_id is None or line.id < before_id)
        matching = self._filter(older, actor, result, query)
        page = list(itertools.islice(matching, max(limit, 1)))
        has_more = next(matching, None) is not None
        return {
            "entries": page,
            "has_more": has_more,
            "next_before_id": page[-1]["id"] if page and has_more else None,
            "actors": sorted({line.actor for line in lines if line.actor}),
        }

    def release_idle(self, seconds: float) -> None:
        self._reader.release_idle(seconds)

    def export_csv_rows(self, *, actor: str = "", result: str = "", query: str = "") -> Iterable[List[str]]:
        yield ["id", "time", "actor", "ip", "action", "method", "path", "status", "result", "detail", "action_en"]
        for e in self.filtered(actor=actor, result=result, query=query):
            yield [
                str(e.get("id", "")), str(e.get("time", "")), str(e.get("actor", "")), str(e.get("ip", "")),
                str(e.get("action", "")), str(e.get("method", "")), str(e.get("path", "")),
                str(e.get("status", "")), str(e.get("result", "")),
                json.dumps(e.get("detail") or {}, ensure_ascii=False) if e.get("detail") else "",
                str(e.get("action_en", "")),
            ]
