"""照片儲存空間：剩餘容量，以及是否該提醒管理員或暫停受理自拍。"""

import shutil
from typing import Any, Dict

from app import app_state, config


def status() -> Dict[str, Any]:
    """low = 該提醒管理員；blocked = 已低於警戒值，自拍合成會被拒絕。讀不到容量時視為已滿。"""
    try:
        usage = shutil.disk_usage(config.INCOMING_DIR)
        free, total = usage.free, usage.total
    except OSError:
        free = total = 0
    blocked = free < app_state.setting("min_free_storage_bytes")
    return {
        "free_bytes": free,
        "total_bytes": total,
        "blocked": blocked,
        "low": blocked or free < app_state.setting("low_storage_warning_bytes"),
    }
