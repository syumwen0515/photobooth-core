"""上次確認過的系統參數（安全設定的備份）：設定檔讀不出來、內容無效或意外消失時，用它維持原本的限制。

放在受保護資料夾，不在 storage 裡，才能分辨「從來沒有設定過」和「設定檔不見了」。由服務在載入或儲存有效的設定後
更新；系統重置、初始化清除，以及還原沒有設定檔的備份時清掉。內容是存取限制與防護參數，沒有秘密。
"""

import json
import logging
from typing import Any, Dict, Optional

from app import config, private_dir

logger = logging.getLogger(__name__)

_LABEL = "系統參數的確認紀錄"


class RecordUnreadableError(RuntimeError):
    """紀錄存在（或無法確認是否存在）但不能採用。"""


def read() -> Optional[Dict[str, Any]]:
    """沒有紀錄時回傳 None：這台主機還沒有用這個版本確認過設定。"""
    if not private_dir.exists():
        return None
    try:
        raw = private_dir.read_file(config.SETTINGS_RECORD_FILE_NAME, _LABEL)
        if raw is None:
            return None
        settings = json.loads(raw)
        if not isinstance(settings, dict):
            raise ValueError("內容格式不正確")
        return settings
    except (OSError, ValueError, RecursionError, private_dir.PrivateDirError) as exc:
        raise RecordUnreadableError(str(exc)) from exc


def write(settings: Dict[str, Any]) -> bool:
    """回傳是否已經寫入；寫不進去時由呼叫端之後再試。"""
    try:
        content = json.dumps(settings, ensure_ascii=False).encode("utf-8")
        if len(content) > config.MFA_SECRET_FILE_MAX_BYTES:  # 超過讀取上限；留著舊的可能比現在寬鬆
            private_dir.delete_file(config.SETTINGS_RECORD_FILE_NAME)
            logger.warning("⚠ 系統參數太長，沒有保留確認紀錄；設定檔損壞時只能使用預設值")
            return True
        private_dir.replace_file(config.SETTINGS_RECORD_FILE_NAME, content, _LABEL)
        return True
    except (OSError, private_dir.PrivateDirError) as exc:
        logger.debug("系統參數的確認紀錄無法寫入：%s", exc)
        return False


def clear() -> None:
    """設定檔依使用者的操作而不存在時呼叫。失敗時拋出 OSError 或 PrivateDirError。"""
    if private_dir.exists():
        private_dir.delete_file(config.SETTINGS_RECORD_FILE_NAME)
