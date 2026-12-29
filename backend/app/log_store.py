"""
後台「維護 → 系統日誌」的日誌檔寫入與讀取。

服務原本只把日誌輸出到 stderr（systemd 下進 journald、Windows 下在主控台視窗），
後台無法讀取；這裡另外寫一份輪替日誌檔，並提供篩選、分頁與匯出。

- 寫入時即遮蔽密碼、Token、Cookie、取件碼與已知憑證值，日誌檔本身不含這些資料；
  讀取時再遮蔽一次，涵蓋寫入後才設定的憑證。
- 多行訊息（例如 traceback）的後續行一律縮排，讓「行首是 [時間] 等級:」只會是新紀錄的開頭，
  避免訊息內容偽造出另一筆紀錄。
- IP 位址可在讀取時選擇遮蔽（預設遮蔽，方便把下載的日誌交給他人排查）。
"""

from __future__ import annotations

import contextlib
import ipaddress
import itertools
import logging
import re
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from app.append_log import AppendOnlyFiles

LEVEL_ORDER = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
REDACTED = "***"
CONTINUATION_INDENT = "    "
MIN_SECRET_LENGTH = 6
SECRETS_CACHE_SECONDS = 30.0  # 每筆日誌都會遮蔽，已知憑證值不必每次重讀設定檔

_RECORD_HEAD = re.compile(
    r"^\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\] (?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL): "
)
_KEY_VALUE = re.compile(
    r"(?i)(?P<key>\b(?:password|passwd|pwd|secret|token|auth_?token|access_?token|refresh_?token|"
    r"channel_secret|channel_access_token|api_?key|csrf_?token|x-csrf-token|pb_session|pb_mfa|recovery_?codes?|setup_?code|session_?id|"
    r"cookie|authorization)\b[\"']?\s*[:=]\s*[\"']?)(?P<value>(?:bearer\s+|basic\s+)?[^\s\"'&,;}]+)"
)
# 舊版會把隨機產生的初次 admin 密碼寫進日誌（「初次啟動管理員密碼（請立即保存）：xxx」），
# 讀取舊日誌檔時一併遮蔽
_LEGACY_INITIAL_PASSWORD = re.compile(r"(管理員密碼（[^）\n]*）[：:]\s*)(\S+)")
# 舊版會把取件碼寫進日誌（「取件碼已指派: a.jpg → AB12CD」），讀取舊日誌檔時一併遮蔽
_LEGACY_PICKUP_CODE = re.compile(r"((?:取件碼已指派|管理員上傳照片|客戶自拍合成): .+? → )(\S+)")
# LINE 使用者 ID（舊版會寫進日誌；LINE SDK 的錯誤訊息也可能帶到）
_LINE_USER_ID = re.compile(r"\bU[0-9a-f]{32}\b")
# 後台搜尋照片的文字可能是取件碼（uvicorn 的存取紀錄帶著完整網址）
_SEARCH_QUERY = re.compile(r"(?i)([?&]q=)([^&\s\"'#]+)")
_OTPAUTH = re.compile(r"(?i)otpauth://\S+")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
_IPV4 = re.compile(r"(?<![\w.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\w.])")
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")


class Redactor:
    def __init__(self, code_path_prefixes: Sequence[str] = (),
                 secrets_provider: Optional[Callable[[], Iterable[str]]] = None):
        self._code_paths = (
            re.compile("(" + "|".join(re.escape(p) for p in code_path_prefixes) + r")([^/\s?\"'#]+)")
            if code_path_prefixes else None
        )
        self._secrets_provider = secrets_provider
        self._secrets_cache: List[str] = []
        self._secrets_loaded_at: Optional[float] = None
        self._secrets_version = 0
        self._secrets_lock = threading.Lock()

    def invalidate_secrets(self) -> None:
        """憑證變更（例如後台儲存 LINE／ngrok 設定）後呼叫，下一筆日誌就會遮蔽新值。"""
        with self._secrets_lock:
            self._secrets_loaded_at = None

    def _known_secrets(self) -> List[str]:
        if self._secrets_provider is None:
            return []
        now = time.monotonic()
        with self._secrets_lock:
            if self._secrets_loaded_at is not None and now - self._secrets_loaded_at < SECRETS_CACHE_SECONDS:
                return self._secrets_cache
            try:
                values = {str(v) for v in self._secrets_provider() if v}
            except Exception:
                values = set()
            # 長的先換，避免短值先換掉長值的一部分
            secrets = sorted((v for v in values if len(v) >= MIN_SECRET_LENGTH), key=lambda v: (-len(v), v))
            if secrets != self._secrets_cache:
                self._secrets_cache = secrets
                self._secrets_version += 1
            self._secrets_loaded_at = now
            return self._secrets_cache

    def secrets_version(self) -> int:
        """已知憑證每次改變就會增加；已遮蔽過的文字只在版本相同時可以重複使用。"""
        self._known_secrets()
        with self._secrets_lock:
            return self._secrets_version

    def hide_known_secrets(self, text: str) -> str:
        """只遮蔽目前設定的憑證本身，不改動其他文字；給畫面上的錯誤訊息使用。"""
        for secret in self._known_secrets():
            text = text.replace(secret, REDACTED)
        return text

    def redact(self, text: str) -> str:
        text = self.hide_known_secrets(text)
        text = _LEGACY_INITIAL_PASSWORD.sub(lambda m: m.group(1) + REDACTED, text)
        text = _LEGACY_PICKUP_CODE.sub(lambda m: m.group(1) + REDACTED, text)
        text = _LINE_USER_ID.sub("U" + REDACTED, text)
        text = _OTPAUTH.sub("otpauth://" + REDACTED, text)
        text = _SEARCH_QUERY.sub(lambda m: m.group(1) + REDACTED, text)
        text = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
        text = _KEY_VALUE.sub(
            lambda m: m.group("key") + (REDACTED if m.group("value") != REDACTED else m.group("value")), text,
        )
        if self._code_paths is not None:
            text = self._code_paths.sub(lambda m: m.group(1) + REDACTED, text)
        return text


def mask_ips(text: str) -> str:
    def v4(m: re.Match) -> str:
        parts = m.groups()
        if any(int(p) > 255 for p in parts):
            return m.group(0)
        return f"{parts[0]}.{parts[1]}.x.x"

    def v6(m: re.Match) -> str:
        raw = m.group(0)
        try:
            addr = ipaddress.IPv6Address(raw)
        except ValueError:
            return raw
        if addr.is_loopback:
            return raw
        groups = addr.exploded.split(":")
        return f"{groups[0].lstrip('0') or '0'}:{groups[1].lstrip('0') or '0'}:x:x::"

    return _IPV6.sub(v6, _IPV4.sub(v4, text))


class _FileFormatter(logging.Formatter):
    def __init__(self, fmt: str, redactor: Redactor):
        super().__init__(fmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        try:
            text = self._redactor.redact(text)
        except Exception:  # 和 RedactingFormatter 相同：遮蔽失敗時不寫入原文
            text = f"[{self.formatTime(record)}] {record.levelname}: （日誌遮蔽失敗，內容已省略）"
        lines = text.splitlines() or [""]
        return "\n".join([lines[0]] + [CONTINUATION_INDENT + line for line in lines[1:]])


class RedactingFormatter(logging.Formatter):
    """包住既有的 formatter，輸出前先遮蔽；讓終端機／journald 與日誌檔用同一套規則。"""

    def __init__(self, inner: Optional[logging.Formatter], redactor: Redactor):
        super().__init__()
        self._inner = inner or logging.Formatter()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        text = self._inner.format(record)
        try:
            return self._redactor.redact(text)
        except Exception:  # 遮蔽失敗時不輸出原文，也不能讓記日誌影響服務
            return f"{record.levelname}: （日誌遮蔽失敗，內容已省略）"


def redact_handlers(loggers: Iterable[logging.Logger], redactor: Redactor) -> None:
    """讓這些 logger 目前的輸出（uvicorn 與 basicConfig 建立的 stderr／stdout）也先遮蔽。"""
    for target in loggers:
        for handler in target.handlers:
            if not isinstance(handler.formatter, (RedactingFormatter, _FileFormatter)):
                handler.setFormatter(RedactingFormatter(handler.formatter, redactor))


class _SkipAccessPaths(logging.Filter):
    """不把指定路徑的 uvicorn 存取紀錄寫進日誌檔（例如後台每 5 秒讀取日誌本身，避免洗版）。"""

    def __init__(self, paths: Sequence[str]):
        super().__init__()
        self._paths = tuple(paths)

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "uvicorn.access" or not self._paths:
            return True
        args = record.args if isinstance(record.args, tuple) else ()
        if len(args) >= 3 and isinstance(args[2], str):
            path = args[2].split("?", 1)[0]
            return path not in self._paths
        return True


class _Record:
    """日誌檔的一筆紀錄；遮蔽後的文字在第一次需要時才產生並保留。"""
    __slots__ = ("ts", "level", "raw", "_version", "_redacted", "_masked")

    def __init__(self, ts: str, level: str, raw: str):
        self.ts = ts
        self.level = level
        self.raw = raw
        self._version = -1
        self._redacted = ""
        self._masked: Optional[str] = None

    def append(self, line: str) -> None:
        self.raw += "\n" + line
        self._version = -1

    def text(self, redactor: Redactor, version: int, hide_ips: bool) -> str:
        if self._version != version:
            redacted = redactor.redact(self.raw)
            self._redacted = self.raw if redacted == self.raw else redacted  # 內容相同時不多佔一份記憶體
            self._masked = None
            self._version = version
        if not hide_ips:
            return self._redacted
        if self._masked is None:
            masked = mask_ips(self._redacted)
            self._masked = self._redacted if masked == self._redacted else masked
        return self._masked


def _parse_records(chunk: bytes, records: List[_Record]) -> None:
    for line in chunk.decode("utf-8", errors="replace").splitlines():
        match = _RECORD_HEAD.match(line)
        if match:
            records.append(_Record(match.group("ts"), match.group("level"), line))
        elif records:
            records[-1].append(line)
        elif line.strip():
            records.append(_Record("", "INFO", line))  # 檔案開頭殘留的續行


class LogStore:
    def __init__(self, directory: Path, filename: str, max_bytes: int, backup_count: int,
                 log_format: str, redactor: Redactor, skip_access_paths: Sequence[str] = ()):
        self.directory = Path(directory)
        self.path = self.directory / filename
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.redactor = redactor
        self._log_format = log_format
        self._skip_access_paths = tuple(skip_access_paths)
        self._handler: Optional[RotatingFileHandler] = None
        self._lock = threading.Lock()
        self._reader: AppendOnlyFiles[_Record] = AppendOnlyFiles(_parse_records)
        self.error: Optional[str] = None

    @property
    def enabled(self) -> bool:
        return self._handler is not None

    def install(self, loggers: Sequence[logging.Logger]) -> bool:
        """建立日誌檔 handler 並掛到指定 logger；失敗時記錄原因、服務照常運作。"""
        with self._lock:
            if self._handler is not None:
                return True
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    self.path, maxBytes=self.max_bytes, backupCount=self.backup_count, encoding="utf-8",
                )
            except OSError as exc:
                self.error = f"無法寫入日誌目錄 {self.directory}：{exc}"
                return False
            handler.setFormatter(_FileFormatter(self._log_format, self.redactor))
            handler.addFilter(_SkipAccessPaths(self._skip_access_paths))
            for target in loggers:
                target.addHandler(handler)
            self._handler = handler
            self._loggers = list(loggers)
            self.error = None
            return True

    def uninstall(self) -> None:
        with self._lock:
            if self._handler is None:
                return
            for target in getattr(self, "_loggers", []):
                target.removeHandler(self._handler)
            self._handler.close()
            self._handler = None

    def files(self) -> List[Path]:
        """由舊到新排列的日誌檔（photobooth.log.N … photobooth.log）。"""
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

    def _records(self) -> List[_Record]:
        """由舊到新的所有紀錄；只讀取上次之後新增的內容。呼叫時須持有 self._reader.lock。"""
        # 日誌 handler 的鎖：讀檔途中不會輪替（Windows 上開啟中的檔案也無法改名）
        write_lock = (self._handler.lock if self._handler is not None else None) or contextlib.nullcontext()
        return [record for records in self._reader.items(self.files, write_lock) for record in records]

    def _matching(self, records: Iterable[_Record], min_level: str, query: str,
                  hide_ips: bool) -> Iterator[Tuple[str, str, str]]:
        """依序產生符合條件的紀錄；只有實際取用到的才會遮蔽。"""
        threshold = LEVEL_ORDER.get(min_level.upper(), 0)
        needle = query.strip().lower()
        version = self.redactor.secrets_version()
        for record in records:
            if LEVEL_ORDER.get(record.level, 0) < threshold:
                continue
            text = record.text(self.redactor, version, hide_ips)
            if needle and needle not in text.lower():
                continue
            yield record.ts, record.level, text

    def read(self, *, min_level: str = "DEBUG", query: str = "", hide_ips: bool = True,
             limit: int = 200, before: Optional[str] = None, before_keep: int = 0) -> Dict[str, object]:
        """回傳最新（或游標之前）的 limit 筆，順序由舊到新。

        游標是目前畫面最舊一筆的時間戳 before，加上同一時間戳中比它更早、尚未顯示的筆數 before_keep。
        新紀錄只會加在最後面，所以持續寫入時「載入更早」也不會重複或漏掉。
        """
        limit = max(limit, 1)
        with self._reader.lock:
            records = self._records()
            if before is not None:
                first = next((i for i, r in enumerate(records) if r.ts >= before), len(records))
                same = itertools.takewhile(lambda r: r.ts == before, itertools.islice(records, first, None))
                kept = list(itertools.islice(self._matching(same, min_level, query, hide_ips), max(before_keep, 0)))
                records = records[:first]
            else:
                kept = []
            # 從最新的往回找，找滿一頁就停，不必處理全部的紀錄
            newest_first = itertools.chain(
                reversed(kept), self._matching(reversed(records), min_level, query, hide_ips))
            page = list(itertools.islice(newest_first, limit))
            following = next(newest_first, None)
            has_more = following is not None
            cursor = None
            if has_more:
                oldest = page[-1][0]
                keep = 0
                while following is not None and following[0] == oldest:
                    keep += 1
                    following = next(newest_first, None)
                cursor = {"before": oldest, "before_keep": keep}
        page.reverse()
        return {
            "entries": [{"ts": ts, "level": level, "text": text} for ts, level, text in page],
            "has_more": has_more,
            "cursor": cursor,
        }

    def export(self, *, min_level: str = "DEBUG", query: str = "", hide_ips: bool = True) -> str:
        with self._reader.lock:
            return "".join(
                text + "\n" for _, _, text in self._matching(self._records(), min_level, query, hide_ips))

    def release_idle(self, seconds: float) -> None:
        self._reader.release_idle(seconds)
