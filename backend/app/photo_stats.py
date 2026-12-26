"""活動統計：拍攝數、取件數與模板使用次數。

只存數字與「尚未取件」的檔名，不存取件碼、IP 或任何客人資料。照片刪除後數字仍保留，
所以統計反映整場活動，而不是目前剩下的照片。寫入失敗只記日誌，不影響拍攝與取件。
"""

import logging
from datetime import datetime
from typing import Any, Dict, Iterable, Optional, Sequence

from app import config, template_store
from app.persistence import atomic_write_json, read_json, set_damaged_aside

logger = logging.getLogger(__name__)

SOURCES = ("camera", "upload", "selfie")
_cache: Optional[Dict[str, Any]] = None


def _empty() -> Dict[str, Any]:
    # pending：已拍攝、還沒取件的照片（檔名 → 拍攝日期），用來判斷第一次取件
    return {"since": datetime.now().isoformat(timespec="seconds"), "days": {}, "templates": {}, "pending": {}}


def _valid(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and isinstance(data.get("since"), str)
        and all(isinstance(data.get(key), dict) for key in ("days", "templates", "pending"))
    )


def _load() -> Dict[str, Any]:
    global _cache
    if _cache is None:
        try:
            data = read_json(config.PHOTO_STATS_FILE, _valid)
        except OSError as exc:
            logger.error("活動統計無法讀取，這次不計入: %s", exc)
            return _empty()  # 不快取：檔案還在，之後再讀
        _cache = data or _empty()
        if data is None:
            try:
                set_damaged_aside(config.PHOTO_STATS_FILE, keep_warning=True)  # 沒有設定頁可以重新儲存，提醒到重新啟動為止
            except OSError as exc:
                logger.error("損壞的活動統計無法保留，暫不寫入新的統計: %s", exc)
                return _cache
            _save()  # 固定「開始統計」的時間
    return _cache


def _save() -> None:
    if _cache is None:
        return
    try:
        atomic_write_json(config.PHOTO_STATS_FILE, _cache, indent=None)
    except OSError as exc:
        logger.error("活動統計寫入失敗: %s", exc)


def init() -> None:
    _load()


def clear_cache() -> None:
    """統計檔被還原取代後呼叫，下次使用時重新讀取。"""
    global _cache
    _cache = None


def reset() -> None:
    global _cache
    _cache = _empty()
    _save()


def record_capture(filename: str, source: str, template: Optional[Dict[str, Any]] = None) -> None:
    record_captures([filename], source, template)


def record_captures(filenames: Sequence[str], source: str, template: Optional[Dict[str, Any]] = None) -> None:
    """同一個來源的多張照片一起計入，只寫入一次。"""
    if not filenames:
        return
    data = _load()
    day = datetime.now().date().isoformat()
    counts = data["days"].setdefault(day, {})
    counts[source] = counts.get(source, 0) + len(filenames)
    data["pending"].update({filename: day for filename in filenames})
    if template:
        entry = data["templates"].setdefault(template["id"], {"count": 0})
        entry["name"] = template["name"]
        entry["count"] += len(filenames)
    _save()


def record_pickup(filename: str) -> None:
    """客人下載原圖時呼叫；每張照片只算第一次，並記在拍攝那天。"""
    data = _load()
    day = data["pending"].pop(filename, None)
    if day is None:
        return
    counts = data["days"].setdefault(day, {})
    counts["picked"] = counts.get("picked", 0) + 1
    _save()


def forget(filenames: Iterable[str]) -> None:
    """照片刪除後不再等待取件；已計入的拍攝數保留。"""
    data = _load()
    if [name for name in filenames if data["pending"].pop(name, None)]:
        _save()


def _row(counts: Dict[str, int]) -> Dict[str, int]:
    row = {source: counts.get(source, 0) for source in SOURCES}
    row["total"] = sum(row.values())
    row["picked"] = counts.get("picked", 0)
    return row


def summary() -> Dict[str, Any]:
    data = _load()
    days = [{"date": day, **_row(counts)} for day, counts in sorted(data["days"].items(), reverse=True)]
    current = template_store.load_templates()
    templates = [
        {
            # 模板改過名就顯示目前的名稱；已刪除的沿用最後一次使用時的名稱
            "name": current[template_id]["name"] if template_id in current else entry["name"],
            "count": entry["count"],
        }
        for template_id, entry in data["templates"].items()
    ]
    return {
        "since": data["since"],
        "totals": {key: sum(day[key] for day in days) for key in (*SOURCES, "total", "picked")},
        "days": days,
        "templates": sorted(templates, key=lambda item: item["count"], reverse=True),
    }
