"""驗證碼（TOTP，RFC 6238）、復原碼與設定授權碼的計算；不讀寫檔案，也不保存狀態。"""

import base64
import hashlib
import hmac
import re
import secrets
import struct
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

from app import config

_TOTP_FORMAT = re.compile(r"[0-9]{6}")
_CODE_CHARS = frozenset(config.MFA_CODE_ALPHABET)


# ── TOTP ────────────────────────────────────────────────────

def new_totp_secret() -> bytes:
    return secrets.token_bytes(config.MFA_TOTP_SECRET_BYTES)


def secret_text(secret: bytes) -> str:
    return base64.b32encode(secret).decode("ascii").rstrip("=")


def otpauth_uri(secret: bytes, username: str) -> str:
    query = urlencode({
        "secret": secret_text(secret), "issuer": config.MFA_ISSUER,
        "algorithm": "SHA1", "digits": config.MFA_TOTP_DIGITS, "period": config.MFA_TOTP_PERIOD_SECONDS,
    })
    return f"otpauth://totp/{quote(config.MFA_ISSUER)}:{quote(username)}?{query}"


def time_step(now: float) -> int:
    return int(now // config.MFA_TOTP_PERIOD_SECONDS)


def totp_at(secret: bytes, step: int) -> str:
    digest = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10 ** config.MFA_TOTP_DIGITS).zfill(config.MFA_TOTP_DIGITS)


def normalize_totp(text: str) -> Optional[str]:
    code = re.sub(r"[\s-]", "", text)
    return code if _TOTP_FORMAT.fullmatch(code) else None


def matching_step(secret: bytes, code: str, now: float) -> Optional[int]:
    """驗證碼符合的時間格（前一格、目前、下一格），沒有時回傳 None。三格都比完，不提早結束。"""
    current = time_step(now)
    matched = None
    for step in (current - 1, current, current + 1):
        if step >= 0 and hmac.compare_digest(totp_at(secret, step), code):
            matched = step  # 由小到大，符合多格時留下最大的
    return matched


# ── 復原碼與設定授權碼 ───────────────────────────────────────

def new_code(length: int) -> str:
    return "".join(secrets.choice(config.MFA_CODE_ALPHABET) for _ in range(length))


def new_recovery_codes() -> List[str]:
    codes: List[str] = []
    while len(codes) < config.MFA_RECOVERY_CODE_COUNT:
        code = new_code(config.MFA_RECOVERY_CODE_LENGTH)
        if code not in codes:
            codes.append(code)
    return codes


def display_code(code: str) -> str:
    size = 4 if len(code) % 4 == 0 else 5
    return "-".join(code[index:index + size] for index in range(0, len(code), size))


def normalize_code(text: str, length: int) -> Optional[str]:
    """忽略大小寫、空格與連字號，並修正容易看錯的字；格式不符時回傳 None，不必計算雜湊。"""
    code = re.sub(r"[\s-]", "", text).upper().translate(str.maketrans("OIL", "011"))
    return code if len(code) == length and _CODE_CHARS.issuperset(code) else None


def _hash(code: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", code.encode("ascii"), salt, iterations, config.MFA_CODE_HASH_BYTES)


def hash_code(code: str) -> Dict[str, Any]:
    """只能在背景執行緒呼叫：每次約 0.1 秒。"""
    salt = secrets.token_bytes(config.MFA_CODE_SALT_BYTES)
    iterations = config.MFA_CODE_HASH_ITERATIONS
    return {
        "version": config.MFA_CODE_HASH_VERSION, "iterations": iterations,
        "salt": salt.hex(), "hash": _hash(code, salt, iterations).hex(),
    }


def matches(code: str, record: Dict[str, Any]) -> bool:
    return hmac.compare_digest(
        _hash(code, bytes.fromhex(record["salt"]), record["iterations"]), bytes.fromhex(record["hash"]),
    )


def matching_index(code: str, records: List[Dict[str, Any]]) -> Optional[int]:
    """符合第幾組。每一組都計算並比較（包含用過的），時間不會透露符合哪一組或剩下幾組。"""
    found = None
    for index, record in enumerate(records):
        if matches(code, record):
            found = index
    return found


def valid_hash_record(record: Any) -> bool:
    if not isinstance(record, dict) or record.get("version") != config.MFA_CODE_HASH_VERSION:
        return False
    iterations = record.get("iterations")
    try:
        return (
            type(iterations) is int and config.MFA_CODE_HASH_ITERATIONS <= iterations <= 10_000_000
            and len(bytes.fromhex(record["salt"])) == config.MFA_CODE_SALT_BYTES
            and len(bytes.fromhex(record["hash"])) == config.MFA_CODE_HASH_BYTES
        )
    except (KeyError, TypeError, ValueError):
        return False
