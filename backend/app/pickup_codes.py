"""取件碼：產生、儲存、查詢，以及猜錯次數過多時的暫停。"""

import hashlib
import json
import logging
import math
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException, Request

from app import app_state, config, rate_limits, request_security, scan_guard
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


class PickupNotFound(Exception):
    """取件碼格式不符、不存在或照片已不在：對外一律同一種回應，不透露是哪一種。"""


def resolve_pickup_code(request: Request, raw_code: Any) -> Tuple[str, Path]:
    """所有公開取件入口（網頁輸入、/download、/api/photo；LINE 另計次數）共用的查詢流程。

    順序：被暫停 → 429；超過每分鐘查詢次數 → 429；格式或查無 → 記一次錯誤並拋 _PickupNotFound。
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
    filename = code_to_file.get(code) if code else None
    if filename:
        file_path = config.INCOMING_DIR / filename
        try:
            file_path.resolve().relative_to(config.INCOMING_DIR.resolve())
        except ValueError:
            file_path = None
        if file_path is not None and file_path.is_file():
            return code, file_path
    _record_pickup_failure(ip, now)
    raise PickupNotFound()


# ── 取件碼儲存（filename → code）────────────────────────────
code_by_file: Dict[str, str] = {}   # filename → code
code_to_file: Dict[str, str] = {}  # code → filename（反向查表）


def load_photo_codes() -> None:
    global code_by_file, code_to_file
    if config.PHOTO_CODES_FILE.exists():
        try:
            photo_codes = json.loads(config.PHOTO_CODES_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("取件碼資料無法讀取，拒絕重新指派: %s", exc)
            raise RuntimeError("取件碼資料無法讀取，請先從備份復原") from exc
        if (
            not isinstance(photo_codes, dict)
            or any(not isinstance(name, str) or not isinstance(code, str) for name, code in photo_codes.items())
            or len(set(photo_codes.values())) != len(photo_codes)
        ):
            logger.error("取件碼資料格式無效，拒絕重新指派")
            raise RuntimeError("取件碼資料格式無效，請先從備份復原")
        code_by_file = photo_codes
        code_to_file = {code: name for name, code in code_by_file.items()}


def save_photo_codes() -> None:
    atomic_write_json(config.PHOTO_CODES_FILE, code_by_file, indent=None)


def _unused_code() -> str:
    for length in (6,) * 20 + (8,) * 20:
        code = _generate_code(length)
        if code not in code_to_file:
            return code
    raise RuntimeError("無法產生唯一取件碼")


def assign_codes(filenames: Iterable[str]) -> None:
    """為還沒有取件碼的照片指派取件碼，全部只寫入一次；寫入失敗時一個都不保留。"""
    added: Dict[str, str] = {}
    try:
        for filename in filenames:
            if filename not in code_by_file:
                code = _unused_code()
                added[filename] = code_by_file[filename] = code
                code_to_file[code] = filename
        if added:
            save_photo_codes()
    except Exception:
        for filename, code in added.items():
            code_by_file.pop(filename, None)
            code_to_file.pop(code, None)
        raise


def assign_code(filename: str) -> str:
    assign_codes([filename])
    return code_by_file[filename]


def lookup_code(code: str) -> Optional[str]:
    """LINE Bot 用：code 必須是 normalize_pickup_code() 整理過的取件碼。"""
    return code_to_file.get(code)


def forget_code(filename: str) -> None:
    """照片已經不在：取件碼失效（呼叫端負責 save_photo_codes()）。"""
    code = code_by_file.pop(filename, None)
    if code:
        code_to_file.pop(code, None)
