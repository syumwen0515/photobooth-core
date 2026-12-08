"""後台可即時調整的系統參數。

每個參數的優先序：
1. 有設定對應環境變數 → 以環境變數為準（已由 config.py 驗證），後台唯讀。
2. storage 內的設定檔（後台儲存）。
3. config.py 的預設值。

設定檔只保存後台改過、且未被環境變數鎖定的參數；讀取時無效或超出範圍的值會被忽略並記錄警告。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional

from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)


class SettingsValidationError(ValueError):
    pass


class RuntimeSettings:
    def __init__(self, specs: Iterable[Mapping[str, Any]], path: Path,
                 environ: Optional[Mapping[str, str]] = None):
        self._specs: Dict[str, Dict[str, Any]] = {spec["key"]: dict(spec) for spec in specs}
        self._path = Path(path)
        self._environ = os.environ if environ is None else environ
        self._lock = threading.Lock()
        self._values: Dict[str, Any] = {}
        self._stored: Dict[str, Any] = {}
        self.load()

    # ── 查詢 ────────────────────────────────────────────────
    def get(self, key: str) -> Any:
        return self._values[key]

    def env_locked(self, key: str) -> bool:
        return bool(self._environ.get(self._specs[key]["env"], "").strip())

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
            else:
                item["choices"] = list(spec["choices"])
            items.append(item)
        return items

    # ── 驗證 ────────────────────────────────────────────────
    def _validate(self, key: str, value: Any) -> Any:
        spec = self._specs.get(key)
        if spec is None:
            raise SettingsValidationError(f"未知的設定：{key}")
        if spec["kind"] == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise SettingsValidationError(f"{key} 必須是整數")
            if not spec["min"] <= value <= spec["max"]:
                raise SettingsValidationError(f"{key} 必須介於 {spec['min']} 到 {spec['max']} 之間")
            return value
        if not isinstance(value, str) or value.strip().upper() not in spec["choices"]:
            raise SettingsValidationError(f"{key} 必須是 {', '.join(spec['choices'])} 之一")
        return value.strip().upper()

    # ── 載入與儲存 ──────────────────────────────────────────
    def load(self) -> None:
        """從設定檔重新載入（啟動時與備份還原後呼叫）。"""
        stored: Dict[str, Any] = {}
        raw: Any = {}
        if self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger.warning("系統參數設定檔無法讀取，使用預設值")
                raw = {}
        if not isinstance(raw, dict):
            raw = {}
        for key, value in raw.items():
            try:
                stored[key] = self._validate(key, value)
            except SettingsValidationError as exc:
                logger.warning("略過無效的系統參數：%s", exc)
        with self._lock:
            self._stored = stored
            self._values = self._effective(stored)

    def _effective(self, stored: Mapping[str, Any]) -> Dict[str, Any]:
        values = {}
        for key, spec in self._specs.items():
            if self.env_locked(key) or key not in stored:
                values[key] = spec["default"]
            else:
                values[key] = stored[key]
        return values

    def update(self, changes: Mapping[str, Any]) -> Dict[str, Any]:
        """驗證並儲存變更；回傳實際改變的 {key: (舊值, 新值)}。

        值為 None 代表恢復預設。被環境變數鎖定的參數不可修改。全部通過驗證才會寫入。
        """
        if not isinstance(changes, Mapping) or not changes:
            raise SettingsValidationError("沒有要儲存的設定")
        with self._lock:
            stored = dict(self._stored)
            for key, value in changes.items():
                if key not in self._specs:
                    raise SettingsValidationError(f"未知的設定：{key}")
                if self.env_locked(key):
                    raise SettingsValidationError(
                        f"{key} 由環境變數 {self._specs[key]['env']} 設定，無法在後台修改"
                    )
                if value is None:
                    stored.pop(key, None)
                else:
                    stored[key] = self._validate(key, value)
            new_values = self._effective(stored)
            if stored != self._stored:
                atomic_write_json(self._path, stored)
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
            self._stored = {}
            self._values = self._effective({})
