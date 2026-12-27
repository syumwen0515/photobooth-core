"""後台可即時調整的系統參數。

每個參數的優先序：
1. 有設定對應環境變數 → 以環境變數為準（已由 config.py 驗證），後台唯讀。
2. storage 內的設定檔（後台儲存）。
3. config.py 的預設值。

設定檔只保存後台改過、且未被環境變數鎖定的參數。

讀取時的原則（啟動、重新載入與還原後相同）：安全設定（guard 是 access 或 protection）有任何一項不能採用，整份檔案就不採用，
改用上次確認過的設定；執行中在記憶體，重新啟動後在 settings_record。兩者都沒有時，有效的項目照用、其他是預設值，並標示為
restricted：後台只能在伺服器本機開啟、不能修改參數，也不能啟動對外通道，直到在伺服器上執行 settings_cli repair。
不認得的項目與無效的維運參數只忽略並記錄警告；被環境變數鎖定的項目不看檔案內容。
"""
from __future__ import annotations

import ipaddress
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple

from app.origins import normalize_origin
from app.persistence import atomic_write_json, read_json

logger = logging.getLogger(__name__)


class SettingsValidationError(ValueError):
    pass


class Problem(NamedTuple):
    """設定檔不能採用的原因。"""
    reason: str             # PROBLEMS 的鍵
    keys: Tuple[str, ...]   # 檔案裡不能採用的安全設定
    certain: bool           # 正在使用上次確認過的設定；否則這些項目是預設值


PROBLEMS = {
    "damaged": "內容損壞", "unreadable": "無法讀取", "invalid": "有無效的安全設定", "missing": "不見了",
    "unknown": "不存在，而且無法確認是不是遺失",
}
REPAIR_HINT = "請在伺服器上以服務帳號執行 python -m app.settings_cli repair"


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
                 environ: Optional[Mapping[str, str]] = None, record: Any = None):
        """record 是 settings_record 模組；不提供時只在記憶體保留上次確認過的設定。"""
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
        self._record = record
        self._verified: Optional[Dict[str, Any]] = None  # 上次確認過的檔案內容
        self._record_due = False                         # 還沒有寫進 settings_record
        self.problem: Optional[Problem] = None
        self._unreported = False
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

    @property
    def restricted(self) -> bool:
        """有安全設定無法得知：不能修改參數，也不能啟動對外通道。"""
        return self.problem is not None and not self.problem.certain and bool(self.problem.keys)

    def is_unknown(self, key: str) -> bool:
        return self.restricted and key in self.problem.keys

    def problem_text(self) -> str:
        """給日誌、指令與對外通道使用；沒有問題時是空字串。"""
        if self.problem is None:
            return ""
        text = f"系統參數設定檔{PROBLEMS[self.problem.reason]}"
        if self.problem.reason == "invalid":
            text += f"（{'、'.join(self._label(self._specs[key]) for key in self.problem.keys)}）"
        return text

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
        except OSError:
            return ("unreadable",)
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def reload_if_changed(self) -> bool:
        """設定檔被外部修改（例如在伺服器上執行 python -m app.settings_cli）時重新載入；回傳是否重新載入。

        有問題時每次都再讀一次：修正權限不會改變檔案的時間與大小。
        """
        before = self.problem
        if self._signature() == self._file_signature:
            if before is None:
                return False
            self.load()
            return self.problem != before
        self.load()
        return True

    def _read_file(self) -> Tuple[Dict[str, Any], Optional[str], List[str]]:
        """回傳 (有效的項目, 不能採用的原因, 不能採用的安全設定)；檔案不存在時原因是 missing。"""
        security = [key for key in self._specs if self.guard(key) != OPERATIONS and not self.env_locked(key)]
        try:
            raw = read_json(self._path, lambda data: isinstance(data, dict))
        except OSError as exc:
            if self.problem is None:
                logger.error("系統參數設定檔無法讀取: %s", exc)
            return {}, "unreadable", security
        if raw is None:
            return {}, "damaged" if os.path.lexists(self._path) else "missing", security
        stored, refused = {}, []
        for key, value in raw.items():
            try:
                stored[key] = self._validate(key, value)
            except SettingsValidationError as exc:
                if key in security:
                    refused.append(key)
                if self.problem is None:
                    logger.warning("系統參數設定檔的 %s 無效：%s", key, exc)
        return stored, "invalid" if refused else None, refused

    def _last_verified(self) -> Tuple[Optional[Dict[str, Any]], bool]:
        """上次確認過的設定，以及是否能確定（紀錄讀不出來時不能當成從來沒有設定過）。"""
        if self._verified is not None or self._record is None:
            return self._verified, True
        try:
            raw = self._record.read()
            return None if raw is None else {
                key: self._validate(key, value) for key, value in raw.items() if key in self._specs}, True
        except (self._record.RecordUnreadableError, SettingsValidationError) as exc:
            logger.warning("⚠ 上次確認過的系統參數無法採用：%s", exc)
            return None, False

    def load(self, *, fresh: bool = False, strict: bool = False) -> None:
        """從設定檔重新載入。不能採用時沿用上次確認過的設定，見檔案開頭。

        fresh：服務啟動時使用，不看載入模組時讀到的內容（可能是還原替換之前的）。
        strict：剛還原完使用。不能採用時拋出例外；檔案不存在代表備份裡沒有設定，不是遺失。
        """
        if fresh or strict:
            self._verified = None
        signature = self._signature()
        stored, reason, refused = self._read_file()
        problem = None
        if strict:
            if reason not in (None, "missing"):
                raise ValueError(f"系統參數設定檔{PROBLEMS[reason]}")
        elif reason is not None:
            verified, certain = self._last_verified()
            if reason == "missing":
                refused = [key for key in refused if key in verified] if verified is not None else [] if certain else refused
                reason = "missing" if certain else "unknown"
            if refused or reason not in ("missing", "unknown"):
                problem = Problem(reason, tuple(refused), verified is not None)
                stored = dict(verified) if verified is not None else stored
        with self._lock:
            self._unreported = problem is not None and (self._unreported or problem != self.problem)
            self.problem = problem
            self._stored = stored
            self._values = self._effective(stored)
            self._file_signature = signature
            if problem is None:
                self._verified, self._record_due = stored, True

    def report_problem(self) -> None:
        """服務套用設定時呼叫；同一個問題只記一次。"""
        if self.problem is None or not self._unreported:
            return
        self._unreported = False
        if self.problem.certain:
            using = "沿用上次確認過的設定"
        elif self.restricted:
            using = "也沒有上次確認過的設定，所以不能修改參數與啟動對外通道"
            if self.is_unknown("admin_allowed_networks"):
                using += "，後台只能在伺服器本機開啟"
        else:
            using = "使用預設值"
        logger.error("✗ %s，%s。%s", self.problem_text(), using, REPAIR_HINT)

    def save_record(self) -> None:
        """把確認過的設定寫進 settings_record；寫不進去時由背景工作再試。受保護資料夾由服務啟動時建立。"""
        if self._record is None or not self._record_due:
            return
        with self._lock:
            verified = self._verified
            if verified is not None and self._record.write(verified):
                self._record_due = False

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
        if self.restricted:
            raise SettingsValidationError(f"{self.problem_text()}，暫時不能修改。{REPAIR_HINT}")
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
            if stored != self._stored or self.problem is not None:
                self._write(stored)
            changed = {
                key: (self._values[key], new_values[key])
                for key in self._specs if self._values[key] != new_values[key]
            }
            self._stored = stored
            self._values = new_values
            return changed

    def _write(self, stored: Dict[str, Any]) -> None:
        """寫入成功就是新的確認過的設定。呼叫時持有 _lock。"""
        atomic_write_json(self._path, stored)
        self._file_signature = self._signature()
        self._verified, self._record_due, self.problem = stored, True, None

    def repair(self, drop: Iterable[str] = ()) -> List[str]:
        """以目前採用的設定重新寫入設定檔（drop 的項目恢復預設），由人在伺服器上確認後執行。

        回傳無法得知原本內容、因此改用預設值的安全設定。
        """
        with self._lock:
            unknown = [key for key in self.problem.keys if key not in drop] if self.restricted else []
            stored = {key: value for key, value in self._stored.items() if key not in drop}
            self._write(stored)
            self._stored = stored
            self._values = self._effective(stored)
            return unknown

    def reset(self) -> None:
        """系統重置：刪除設定檔並恢復預設值（環境變數仍優先）。"""
        with self._lock:
            self._path.unlink(missing_ok=True)
            self._file_signature = None
            self._verified, self._record_due, self.problem = {}, True, None
            self._stored = {}
            self._values = self._effective({})
