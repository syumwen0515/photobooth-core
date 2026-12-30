"""還原備份時的公開相簿：已經隱藏的照片、關閉中的相簿，不會因為還原而重新公開。

和取件授權各自獨立：這裡只看照片檔案與公開相簿自己的設定，不看取件能不能用。
"""

import json
import logging
from pathlib import Path
from typing import AbstractSet, Any, List, Optional

from app import config, persistence

logger = logging.getLogger(__name__)


def _read(path: Path, kind: type) -> Optional[Any]:
    """不存在時是空的（沒有隱藏任何照片、相簿關閉）；讀不出內容時是 None。"""
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return kind()
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning("⚠ 還原時無法讀取 %s，公開相簿採用保守處理：%s", path.name, exc)
        return None
    return value if isinstance(value, kind) else None


def merge(storage_dir: Path, restored_dir: Path, photos: AbstractSet[str], same: AbstractSet[str]) -> List[str]:
    """替換資料之前寫入 restored_dir，回傳給管理員的說明。

    photos 是備份裡的照片，same 是其中確定和目前主機同一張的：目前主機或備份任何一邊隱藏就隱藏。
    其他的可能在備份之後隱藏或刪除過，不能確認原本是不是公開，先隱藏。
    """
    names = (config.GALLERY_HIDDEN_FILE.name, config.GALLERY_CONFIG_FILE.name)
    hidden_now, hidden_then = (_read(folder / names[0], list) for folder in (storage_dir, restored_dir))
    unsure = set(photos - same if hidden_now is not None and hidden_then is not None else photos) - set(map(str, hidden_then or []))
    kept = {str(name) for name in hidden_now or []} & same - {str(name) for name in hidden_then or []}
    hidden = {str(name) for name in hidden_then or []} | kept | unsure
    if hidden or hidden_then is None:
        persistence.atomic_write_json(restored_dir / names[0], sorted(hidden))
    notices = []
    if kept:
        notices.append(f"公開相簿：{len(kept)} 張照片在備份之後才隱藏，還原後維持隱藏")
    if unsure:
        notices.append(f"公開相簿：{len(unsure)} 張照片無法確認目前是否允許公開，已先隱藏。請在「照片」頁確認後，逐張重新顯示")
    settings_now, settings_then = (_read(folder / names[1], dict) for folder in (storage_dir, restored_dir))
    if settings_then and settings_then.get("enabled") and not (settings_now and settings_now.get("enabled") is True):
        persistence.atomic_write_json(restored_dir / names[1], {**settings_then, "enabled": False})
        notices.append("公開相簿：還原前是關閉的，還原後維持關閉。需要時請由 admin 重新開啟")
    return notices
