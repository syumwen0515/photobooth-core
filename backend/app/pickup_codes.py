"""取件碼：產生、查詢，以及猜錯次數過多時的暫停。能不能取件由 pickup_access 判斷。"""

import asyncio
import hashlib
import logging
import math
import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException, Request

from app import app_state, config, pickup_access, pickup_data, rate_limits, request_security, scan_guard
from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)

# 取件碼輸入錯誤紀錄與暫停查詢（來源 IP → 時間戳 / 解除時間）
_pickup_fail_log: Dict[str, List[float]] = {}
_pickup_blocked_until: Dict[str, float] = {}
# ── 取件碼字元表（移除易混淆字元 0/O/1/I）───────────────────
_CODE_CHARS = config.PICKUP_CODE_CHARS
_CODE_CHAR_SET = frozenset(config.PICKUP_CODE_CHARS)
_CODE_SEPARATORS = str.maketrans("", "", config.PICKUP_CODE_SEPARATORS)


def _generate_code(length: int = 6) -> str:
    return "".join(secrets.choice(_CODE_CHARS) for _ in range(length))


def normalize_pickup_code(raw: Any) -> Optional[str]:
    """把使用者輸入轉成標準取件碼；格式不符一律回傳 None（白名單：只接受取件碼字元表與既定長度）。

    全形英數會先轉半形（手機中文輸入法常打出全形），其餘任何字元（引號、斜線、%、控制字元、
    其他語言文字）都直接拒絕，所以後續查表、組網址、放進 HTML 的值只可能是取件碼字元。
    """
    if not isinstance(raw, str) or len(raw) > config.PICKUP_CODE_INPUT_MAX_LENGTH:
        return None
    halfwidth = "".join(
        chr(ord(ch) - 0xFEE0) if "\uff01" <= ch <= "\uff5e" else ch for ch in raw
    )
    stripped = halfwidth.translate(_CODE_SEPARATORS)
    if not stripped.isascii():  # 先擋非 ASCII，避免 "ſ".upper() == "S" 之類的 Unicode 大小寫轉換
        return None
    code = stripped.upper()
    if len(code) not in config.PICKUP_CODE_LENGTHS or not all(ch in _CODE_CHAR_SET for ch in code):
        return None
    return code


def _pickup_block_remaining(ip: str, now: float) -> int:
    """回傳這個來源還要被暫停取件幾秒；0 代表沒有被暫停。"""
    blocked_until = _pickup_blocked_until.get(ip)
    if blocked_until is None:
        return 0
    if blocked_until > now:
        return max(1, math.ceil(blocked_until - now))
    del _pickup_blocked_until[ip]
    return 0


def _record_pickup_failure(ip: str, now: float) -> None:
    cutoff = now - app_state.setting("pickup_fail_window_seconds")
    failures = [t for t in _pickup_fail_log.get(ip, []) if t > cutoff]
    failures.append(now)
    if len(failures) >= app_state.setting("pickup_fail_limit"):
        block_seconds = app_state.setting("pickup_block_duration_seconds")
        _pickup_fail_log.pop(ip, None)
        _pickup_blocked_until[ip] = now + block_seconds
        ip_id = hashlib.blake2s(ip.encode("utf-8"), key=scan_guard.scan_log_key, digest_size=config.SCAN_LOG_DIGEST_BYTES).hexdigest()
        logger.warning("取件碼錯誤次數過多：來源=%s 暫停取件=%s 秒", ip_id, block_seconds)
        return
    _pickup_fail_log[ip] = failures


def cleanup_pickup_records(now: float) -> None:
    cutoff = now - app_state.setting("pickup_fail_window_seconds")
    for ip, failures in list(_pickup_fail_log.items()):
        fresh = [t for t in failures if t > cutoff]
        if fresh:
            _pickup_fail_log[ip] = fresh
        else:
            del _pickup_fail_log[ip]
    for ip, blocked_until in list(_pickup_blocked_until.items()):
        if blocked_until <= now:
            del _pickup_blocked_until[ip]


_recheck_threads = ThreadPoolExecutor(config.PICKUP_RECHECK_THREADS, thread_name_prefix="pickup-check")
_rechecks: Dict[str, "Future[None]"] = {}  # 核對中的取件碼：同一張同時有好幾個請求（頁面、縮圖、原圖）時共用一次讀檔
_rechecks_lock = threading.Lock()


def _recheck(code: str) -> "Future[None]":
    def run() -> None:
        try:
            pickup_access.check_now(code)
        finally:
            with _rechecks_lock:
                del _rechecks[code]

    with _rechecks_lock:
        if code not in _rechecks:
            _rechecks[code] = _recheck_threads.submit(run)
        return _rechecks[code]


async def check_photo(raw_code: Any) -> None:
    """所有公開取件入口在 resolve_pickup_code() 之前呼叫：照片檔案有任何改變時，先核對內容再判斷能不能取件。"""
    code = normalize_pickup_code(raw_code)
    if code and pickup_access.needs_check(code):
        checking = asyncio.wrap_future(_recheck(code))
        try:
            await asyncio.shield(checking)
        except asyncio.CancelledError:  # 客人離線也等它做完：還原與重置以「沒有進行中的請求」判斷可以開始
            await asyncio.wait([checking])
            raise


class PickupNotFound(Exception):
    """取件碼格式不符、不存在或照片已不在：對外一律同一種回應，不透露是哪一種。"""


def resolve_pickup_code(request: Request, raw_code: Any) -> Tuple[str, Path]:
    """所有公開取件入口（網頁輸入、/download、/api/photo；LINE 另計次數）共用的查詢流程。

    順序：被暫停 → 429；超過每分鐘查詢次數 → 429；授權資料讀不到 → 503，不計次；
    格式不符、查無、已停用或暫停 → 都記一次錯誤並拋 PickupNotFound，對外看不出差別。
    成功查詢不會清除錯誤紀錄，避免攻擊者夾帶自己的有效取件碼重設計數。
    """
    ip = rate_limits.rate_limit_key(request_security.get_client_ip(request))
    now = time.monotonic()
    remaining = _pickup_block_remaining(ip, now)
    if remaining:
        raise HTTPException(
            status_code=429, detail="取件碼錯誤次數過多，請稍後再試",
            headers={
                "Retry-After": str(remaining),
                config.RATE_LIMIT_REASON_HEADER: config.RATE_LIMIT_REASON_WRONG_CODES,
            },
        )
    if not rate_limits.check_code_rate_limit(ip):
        raise HTTPException(
            status_code=429, detail="目前使用人數較多，請稍等一下再試",
            headers={
                "Retry-After": str(config.PUBLIC_RATE_WINDOW),
                config.RATE_LIMIT_REASON_HEADER: config.RATE_LIMIT_REASON_BUSY,
            },
        )
    code = normalize_pickup_code(raw_code)
    try:
        path = pickup_access.locate(code or "")
    except pickup_access.UnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if path is not None:
        return code, path
    _record_pickup_failure(ip, now)
    raise PickupNotFound()


# ── 目前可以取件的碼 ─────────────────────────────────────────
# pickup_access 的副本，只用來查詢與顯示，不決定能不能取件。photo_codes.json 是它加上等待確認升級的碼，格式和舊版相同。
code_by_file: Dict[str, str] = {}   # filename → code
code_to_file: Dict[str, str] = {}  # code → filename（反向查表）


def _follow_access(removed: Iterable[str], added: Dict[str, str]) -> None:
    """授權變更後更新副本。新增的寫不進去時不保留；移除的一律移除。"""
    for filename in removed:
        code_to_file.pop(code_by_file.pop(filename, None), None)
    code_by_file.update(added)
    code_to_file.update({code: filename for filename, code in added.items()})
    if not pickup_access.saved():
        return  # 授權保存之後再一起更新
    try:
        save_photo_codes()
    except Exception:
        for filename, code in added.items():
            code_by_file.pop(filename, None)
            code_to_file.pop(code, None)
        raise


pickup_access.on_change(_follow_access)


def load_photo_codes() -> None:
    """載入取件授權，並讓副本跟上。沒有授權紀錄而 photo_codes.json 損壞時拋出 RuntimeError，不重新指派。"""
    global code_by_file, code_to_file
    saved = pickup_access.load()
    code_by_file = pickup_access.usable_codes()
    code_to_file = {code: name for name, code in code_by_file.items()}
    if pickup_access.saved() and saved != _file_content() and (code_by_file or saved or config.PHOTO_CODES_FILE.exists()):
        try:
            save_photo_codes()
        except OSError as exc:
            logger.error("✗ photo_codes.json 無法更新：%s", exc)


def _file_content() -> Dict[str, str]:
    return {**code_by_file, **pickup_access.codes_awaiting_upgrade()}


def save_photo_codes() -> None:
    atomic_write_json(config.PHOTO_CODES_FILE, _file_content(), indent=None, end=config.PICKUP_CODES_MARK)


def _unused_code(data: pickup_data.Data) -> str:
    """沒有用過的取件碼。歷史紀錄不完整時只發 8 碼：以前絕大多數是 6 碼，不會重複。"""
    lengths = (6,) * 20 + (8,) * 20 if pickup_access.history_complete() else (8,) * 40
    for length in lengths:
        code = _generate_code(length)
        if code not in data.by_code and code not in code_to_file and not pickup_access.code_used(code):
            return code
    raise RuntimeError("無法產生唯一取件碼")


def assign_codes(filenames: Iterable[str], *, existing: bool = False) -> None:
    """為還沒有取件碼的照片指派取件碼，全部只寫入一次；寫入失敗時一個都不保留。existing 見 pickup_access.issue()。"""
    pickup_access.issue([name for name in filenames if name not in code_by_file], _unused_code, existing=existing)


def issue_code(filename: str, arrived: Optional[pickup_access.Arrival] = None) -> pickup_access.Issued:
    """收到一張照片（arrived 見 pickup_access.issue()）：建立取件授權並記下內容雜湊。會讀檔與寫檔，不可在事件迴圈裡直接呼叫。"""
    return pickup_access.issue([filename], _unused_code, with_hash=True, arrived=arrived)[filename]


def replace_changed(filename: str, seen: str) -> None:
    """admin 確認檔案已經是另一張照片：原取件碼永久失效，建立新的取件碼。會讀檔與寫檔。"""
    pickup_access.replace_changed_photo(filename, seen, _unused_code)


def reissue(filename: str, seen: str, reopening: bool, terms: Optional[pickup_data.Terms] = None) -> Dict[str, Any]:
    """補發新的取件碼，原本的永久失效。會讀檔與寫檔，不可在事件迴圈裡直接呼叫。"""
    return pickup_access.reissue(filename, seen, _unused_code, reopening, terms)


def reissued(filename: str, seen: str) -> Dict[str, Any]:
    """同一個補發要求重送：確認那個碼現在真的能領到同一張照片，才回傳當時的結果。可能要讀檔，不可在事件迴圈裡直接呼叫。"""
    done = pickup_access.check_reissue(filename, seen).done
    if done and pickup_access.needs_check(done["code"]):
        _recheck(done["code"]).result()
    done = pickup_access.check_reissue(filename, seen).done
    if not done or pickup_access.locate(done["code"]) is None:
        raise pickup_access.ChangedError("已經補發過，但照片檔案或取件狀態之後又改變了。請重新整理，以照片卡片上目前的狀態為準")
    return done


def assign_code(filename: str) -> str:
    return code_by_file.get(filename) or issue_code(filename).code


def lookup_code(code: str) -> Optional[str]:
    """LINE Bot 用，和網頁取件相同的判斷，會等待讀檔，不可在事件迴圈裡呼叫；code 必須是 normalize_pickup_code() 整理過的取件碼。"""
    if pickup_access.needs_check(code):
        _recheck(code).result()
    path = pickup_access.locate(code)
    return path.name if path else None


def forget_codes(filenames: Iterable[str], reason: str = pickup_access.DELETED) -> None:
    """照片已經不在：取件碼失效，不再發給其他照片。會寫檔，不可在事件迴圈裡直接呼叫。"""
    names = list(filenames)
    pickup_access.end(names, reason)
    for filename in names:  # 讀不到授權資料時也不再顯示
        code_to_file.pop(code_by_file.pop(filename, None), None)
