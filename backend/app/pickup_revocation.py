"""子帳號停用取件的次數限制：滾動 10 分鐘內最多 50 張，和刪除照片分開計算。

以 user_id 計算，和登入、裝置、IP 無關；只存在記憶體，服務重新啟動後重新計算（同 photo_deletion）。admin 不受限制。
"""

import threading
import time
from typing import Dict, List, Optional

from app import auth, config


class RevocationRefused(RuntimeError):
    """超過子帳號的限制，沒有停用；訊息可直接顯示。"""


class Entry:
    """某一次停用計入的張數；完成後改成實際停用的張數。"""

    def __init__(self, at: float, count: int) -> None:
        self.at, self.count = at, count


_lock = threading.Lock()
_recent: Dict[str, List[Entry]] = {}  # user_id → 期間內的停用


def reserve(identity: auth.Identity, count: int) -> Optional[Entry]:
    """先計入再執行，同時送出的請求才不會都以為還有額度。放在 web.sensitive_change() 裡面呼叫。"""
    if count == 0 or identity.username == config.SUPER_ADMIN_USERNAME:
        return None
    now, limit = time.monotonic(), config.STAFF_REVOKE_LIMIT
    with _lock:
        kept = [entry for entry in _recent.get(identity.user_id, []) if entry.at > now - config.STAFF_REVOKE_WINDOW_SECONDS]
        used = sum(entry.count for entry in kept)
        if used + count > limit:
            raise RevocationRefused(
                f"子帳號 {config.STAFF_REVOKE_WINDOW_SECONDS // 60} 分鐘內最多停用 {limit} 張照片的取件，目前已停用 {used} 張；"
                "這次沒有停用。需要停用更多請由 admin 操作"
            )
        entry = Entry(now, count)
        _recent[identity.user_id] = [*(item for item in kept if item.count), entry]
        return entry


def settle(entry: Optional[Entry], revoked: int) -> None:
    if entry:
        entry.count = revoked
