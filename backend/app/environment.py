"""環境變數的讀取與檢查：把所有填錯的項目收集起來，啟動時一次列出。"""

import ipaddress
import os
from typing import Callable, List, Optional, Tuple, TypeVar

T = TypeVar("T")
_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")


class ConfigurationError(ValueError):
    """環境變數填錯，服務不能啟動。"""


class Environment:
    """數字、開關與選項留空時視為沒有設定，使用預設值。"""

    def __init__(self) -> None:
        self.problems: List[str] = []  # 填錯就不能啟動
        self.warnings: List[str] = []  # 可以啟動，但設定不會照預期生效

    def _problem(self, name: str, expected: str) -> None:
        self.problems.append(f"{name}={os.getenv(name, '')!r}：{expected}")

    def integer(self, name: str, default: int, minimum: int, maximum: Optional[int] = None) -> int:
        raw = os.getenv(name, "").strip()
        if not raw:
            return default
        expected = f"必須是 {minimum} 到 {maximum} 的整數" if maximum is not None else f"必須是 {minimum} 以上的整數"
        try:
            value = int(raw)
        except ValueError:
            self._problem(name, expected)
            return default
        if value < minimum or (maximum is not None and value > maximum):
            self._problem(name, expected)
            return default
        return value

    def flag(self, name: str, default: bool = False) -> bool:
        raw = os.getenv(name, "").strip().lower()
        if raw in _TRUE:
            return True
        if raw in _FALSE:
            return False
        if raw:
            self._problem(name, "必須是 true 或 false")
        return default

    def choice(self, name: str, default: str, choices: Tuple[str, ...]) -> str:
        value = os.getenv(name, "").strip().upper() or default
        if value not in choices:
            self._problem(name, f"必須是 {'、'.join(choices)} 其中之一")
            return default
        return value

    def items(self, name: str, parse: Callable[[str], T], default: str = "") -> Tuple[T, ...]:
        """逗號分隔的清單；parse 以 ValueError 說明哪裡不對。"""
        result = []
        for item in os.getenv(name, default).split(","):
            if item.strip():
                try:
                    result.append(parse(item.strip()))
                except ValueError as exc:
                    self.problems.append(f"{name}：{exc}")
        return tuple(result)

    def finish(self) -> None:
        if self.problems:
            raise ConfigurationError(
                "環境變數設定有誤，服務沒有啟動。請修正下列項目後再啟動：\n"
                + "\n".join(f"  - {problem}" for problem in self.problems)
            )


def parse_network(value: str) -> "ipaddress.IPv4Network | ipaddress.IPv6Network":
    try:
        return ipaddress.ip_network(value, strict=False)
    except ValueError as exc:
        raise ValueError(f"「{value}」不是有效的 IP 或網段（例如 192.168.1.0/24）") from exc


def parse_scan_path(value: str) -> str:
    path = value.lower().rstrip("/")
    if not path.startswith("/") or path == "/*" or "*" in path[:-1]:
        raise ValueError(f"「{value}」必須是以 / 開頭的路徑，只能在結尾使用 *")
    return path


def parse_scan_suffix(value: str) -> str:
    path = value.lower().rstrip("/")
    if (not path.startswith("/") or "*" in path or "//" in path
            or any(part in (".", "..") for part in path.split("/"))):
        raise ValueError(f"「{value}」必須是以 / 開頭的完整路徑，不能使用 *")
    return path
