"""後台可即時調整的系統參數。

每個參數的優先序：
1. 有設定對應環境變數 → 以環境變數為準（已由 config.py 驗證），後台唯讀。
2. storage 內的設定檔（後台儲存）。
3. config.py 的預設值。

設定檔只保存後台改過、且未被環境變數鎖定的參數；讀取時無效或超出範圍的值會被忽略並記錄警告。
"""
from __future__ import annotations

import ipaddress
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from app.origins import normalize_origin
from app.persistence import atomic_write_json, read_json

logger = logging.getLogger(__name__)


class SettingsValidationError(ValueError):
    pass


LIST_ITEM_MAX_LENGTH = 200

# 儲存時的再次驗證，由嚴格到寬鬆
ACCESS = "access"          # 誰能進入後台：每次驗證
PROTECTION = "protection"  # 登入次數、掃描封鎖等防護：10 分鐘內免重複
OPERATIONS = "operations"  # 磁碟空間提醒等維運：只需要是 admin


# 錯誤訊息會回傳給瀏覽器，所以只說是第幾項、有什麼問題，不重複輸入的內容
def _normalize_network(value: str) -> str:
    try:
        return str(ipaddress.ip_network(value, strict=False))
    except ValueError as exc:
        raise SettingsValidationError("不是有效的 IP 或 CIDR 網段") from exc


def _normalize_origin(value: str) -> str:
    try:
        return normalize_origin(value)
    except ValueError as exc:
        raise SettingsValidationError("必須是完整的來源，例如 https://photo.example.com（不含路徑，也不能使用 *）") from exc


def _normalize_scan_path(value: str) -> str:
    path = value.lower().rstrip("/")
    if not path.startswith("/") or path == "/*" or "*" in path[:-1] or "//" in path:
        raise SettingsValidationError("必須是以 / 開頭的路徑，只能在結尾使用 *")
    return path


def _normalize_scan_suffix(value: str) -> str:
    path = value.lower().rstrip("/")
    if (not path.startswith("/") or "*" in path or "//" in path
            or any(part in (".", "..") for part in path.split("/"))):
        raise SettingsValidationError("必須是以 / 開頭的完整路徑結尾，不能使用 *")
    return path


LIST_ITEM_NORMALIZERS: Dict[str, Callable[[str], str]] = {
    "network": _normalize_network,
    "origin": _normalize_origin,
    "scan_path": _normalize_scan_path,
    "scan_suffix": _normalize_scan_suffix,
}


class RuntimeSettings:
    def __init__(self, specs: Iterable[Mapping[str, Any]], path: Path,
                 environ: Optional[Mapping[str, str]] = None):
        self._specs: Dict[str, Dict[str, Any]] = {spec["key"]: dict(spec) for spec in specs}
        for spec in self._specs.values():
            if spec["kind"] == "list":
                spec["default"] = [str(item) for item in spec["default"]]
        self._path = Path(path)
        self._environ = os.environ if environ is None else environ
        self._lock = threading.Lock()
        self._values: Dict[str, Any] = {}
        self._stored: Dict[str, Any] = {}
        self._file_signature: Optional[tuple] = None
        self.load()

    # ── 查詢 ────────────────────────────────────────────────
    def get(self, key: str) -> Any:
        return self._values[key]

    def env_locked(self, key: str) -> bool:
        spec = self._specs[key]
        if spec["kind"] == "list":
            # 清單型環境變數設為空字串也有意義（停用該清單），只要有設定就以環境變數為準
            return spec["env"] in self._environ
        return bool(self._environ.get(spec["env"], "").strip())

    def guard(self, key: str) -> str:
        """儲存這個參數需要的再次驗證；沒有標示或不認得的參數採用最嚴格的。"""
        return self._specs.get(key, {}).get("guard", ACCESS)

    def describe(self) -> list[Dict[str, Any]]:
        items = []
        for key, spec in self._specs.items():
            item = {
                "key": key,
                "env": spec["env"],
                "kind": spec["kind"],
                "value": self._values[key],
                "default": spec["default"],
                "env_locked": self.env_locked(key),
                "customized": key in self._stored and not self.env_locked(key),
            }
            if spec["kind"] == "int":
                item.update(min=spec["min"], max=spec["max"], ui_scale=spec.get("ui_scale", 1))
            elif spec["kind"] == "list":
                item.update(
                    value=list(self._values[key]), default=list(spec["default"]),
                    item=spec["item"], max_items=spec["max_items"], password=self.guard(key) == ACCESS,
                )
            else:
                item["choices"] = list(spec["choices"])
            items.append(item)
        return items

    # ── 驗證 ────────────────────────────────────────────────
    @staticmethod
    def _label(spec: Mapping[str, Any]) -> str:
        return spec.get("label", spec["key"])

    @staticmethod
    def _shown(spec: Mapping[str, Any], value: int) -> str:
        """換算成畫面上的單位，例如 300 秒顯示成 5。"""
        shown = value / spec.get("ui_scale", 1)
        return str(int(shown)) if shown == int(shown) else str(round(shown, 2))

    def _validate(self, key: str, value: Any) -> Any:
        spec = self._specs.get(key)
        if spec is None:
            raise SettingsValidationError("有不認得的設定，請重新整理頁面後再試")
        label = self._label(spec)
        if spec["kind"] == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise SettingsValidationError(f"「{label}」必須是整數")
            if not spec["min"] <= value <= spec["max"]:
                raise SettingsValidationError(
                    f"「{label}」必須介於 {self._shown(spec, spec['min'])} 到 {self._shown(spec, spec['max'])} "
                    f"{spec['unit'] + ' ' if spec.get('unit') else ''}之間")
            return value
        if spec["kind"] == "list":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise SettingsValidationError(f"「{label}」必須是文字清單")
            normalize = LIST_ITEM_NORMALIZERS[spec["item"]]
            result: list[str] = []
            for position, raw in enumerate(value, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                if len(raw) > LIST_ITEM_MAX_LENGTH:
                    raise SettingsValidationError(f"「{label}」第 {position} 項過長（最多 {LIST_ITEM_MAX_LENGTH} 字元）")
                try:
                    item = normalize(raw)
                except SettingsValidationError as exc:
                    raise SettingsValidationError(f"「{label}」第 {position} 項{exc}") from exc
                if item not in result:
                    result.append(item)
            if len(result) > spec["max_items"]:
                raise SettingsValidationError(f"「{label}」最多 {spec['max_items']} 項")
            return result
        if not isinstance(value, str) or value.strip().upper() not in spec["choices"]:
            raise SettingsValidationError(f"「{label}」必須是 {', '.join(spec['choices'])} 之一")
        return value.strip().upper()

    # ── 載入與儲存 ──────────────────────────────────────────
    def _signature(self) -> Optional[tuple]:
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            return None
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def reload_if_changed(self) -> bool:
        """設定檔被外部修改（例如在伺服器上執行 python -m app.settings_cli）時重新載入；回傳是否重新載入。"""
        if self._signature() == self._file_signature:
            return False
        self.load(keep_if_damaged=True)
        return True

    def load(self, keep_if_damaged: bool = False, strict: bool = False) -> None:
        """從設定檔重新載入（啟動時與備份還原後呼叫）。

        keep_if_damaged：執行中檔案被改壞（或正在寫入）時沿用目前的值，IP 白名單等限制才不會突然消失。
        strict：檔案存在但讀不出來或內容損壞時拋出例外，不使用預設值（剛還原完，沿用或預設都可能放寬限制）。
        """
        signature = self._signature()
        stored: Dict[str, Any] = {}
        try:
            raw = read_json(self._path, lambda data: isinstance(data, dict))
        except OSError as exc:
            if strict:
                raise
            logger.error("系統參數設定檔無法讀取，使用預設值: %s", exc)
            raw = None
        if raw is None:
            if strict and self._path.exists():
                raise ValueError("系統參數設定檔內容損壞")
            if keep_if_damaged and signature is not None:
                with self._lock:
                    self._file_signature = signature
                return
            raw = {}
        for key, value in raw.items():
            try:
                stored[key] = self._validate(key, value)
            except SettingsValidationError as exc:
                logger.warning("略過無效的系統參數 %s：%s", key, exc)
        with self._lock:
            self._stored = stored
            self._values = self._effective(stored)
            self._file_signature = signature

    def _effective(self, stored: Mapping[str, Any]) -> Dict[str, Any]:
        values = {}
        for key, spec in self._specs.items():
            if self.env_locked(key) or key not in stored:
                values[key] = spec["default"]
            else:
                values[key] = stored[key]
        return values

    def _apply(self, changes: Mapping[str, Any],
               check: Optional[Callable[[Mapping[str, Any]], None]]) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """套用後要保存的內容與完整設定值；有任何一項無效就拋出例外。呼叫時持有 _lock。"""
        if not isinstance(changes, Mapping) or not changes:
            raise SettingsValidationError("沒有要儲存的設定")
        stored = dict(self._stored)
        for key, value in changes.items():
            if key not in self._specs:
                raise SettingsValidationError("有不認得的設定，請重新整理頁面後再試")
            if self.env_locked(key):
                raise SettingsValidationError(
                    f"「{self._label(self._specs[key])}」由環境變數 {self._specs[key]['env']} 設定，無法在後台修改"
                )
            if value is None:
                stored.pop(key, None)
            else:
                stored[key] = self._validate(key, value)
        new_values = self._effective(stored)
        if check is not None:
            check(new_values)
        return stored, new_values

    def validate(self, changes: Mapping[str, Any],
                 check: Optional[Callable[[Mapping[str, Any]], None]] = None) -> None:
        """只檢查，不儲存。"""
        with self._lock:
            self._apply(changes, check)

    def update(self, changes: Mapping[str, Any],
               check: Optional[Callable[[Mapping[str, Any]], None]] = None) -> Dict[str, Any]:
        """驗證並儲存變更；回傳實際改變的 {key: (舊值, 新值)}。

        值為 None 代表恢復預設。被環境變數鎖定的參數不可修改。全部通過驗證才會寫入。
        check 收到套用後的完整設定值，可拋出 SettingsValidationError 拒絕這次變更（例如防止把自己鎖在外面）。
        """
        with self._lock:
            stored, new_values = self._apply(changes, check)
            if stored != self._stored:
                atomic_write_json(self._path, stored)
                self._file_signature = self._signature()
            changed = {
                key: (self._values[key], new_values[key])
                for key in self._specs if self._values[key] != new_values[key]
            }
            self._stored = stored
            self._values = new_values
            return changed

    def reset(self) -> None:
        """系統重置：刪除設定檔並恢復預設值（環境變數仍優先）。"""
        with self._lock:
            self._path.unlink(missing_ok=True)
            self._file_signature = None
            self._stored = {}
            self._values = self._effective({})
