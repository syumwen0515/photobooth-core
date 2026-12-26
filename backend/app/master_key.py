"""MFA 主金鑰：加密 accounts.json 裡的驗證器金鑰。

主金鑰存在 storage 之外，不進備份，所以外流的備份或 storage 副本解不開驗證器金鑰。
只有網站服務啟動時會建立；伺服器指令只檢查，避免檔案擁有者變成別的帳號。
"""

import base64
import binascii
import json
import logging
import secrets
import time
from typing import Any, Dict, NamedTuple, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import account_lock, config, private_dir

logger = logging.getLogger(__name__)

_LABEL = "MFA 主金鑰"


class MasterKeyError(RuntimeError):
    """主金鑰不能使用，或內容無法解密；一律拒絕驗證碼，不會略過 MFA。"""


class _MasterKey(NamedTuple):
    key_id: str
    key: bytes


_startup_problem: Optional[str] = None


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: Any) -> bytes:
    if not isinstance(text, str):
        raise ValueError
    return base64.b64decode(text, validate=True)


def prepare() -> None:
    """服務啟動時呼叫：建立受保護資料夾與主金鑰，或檢查現有的。失敗時服務照常啟動，但 MFA 停用。"""
    global _startup_problem
    _startup_problem = None
    try:
        if private_dir.exists():
            private_dir.check()
        else:
            with account_lock.hold_creation():  # 等進行中的還原完成，之後才可能有人改帳號
                private_dir.ensure()
        with account_lock.hold():
            private_dir.remove_leftovers()
            if private_dir.read_file(config.MFA_KEY_FILE_NAME, _LABEL) is None:
                content = json.dumps({
                    "version": config.MFA_KEY_FORMAT_VERSION, "key_id": secrets.token_hex(8),
                    "key": _b64(secrets.token_bytes(config.MFA_KEY_BYTES)), "created_at": int(time.time()),
                }).encode("ascii")
                if private_dir.create_file(config.MFA_KEY_FILE_NAME, content, _LABEL):
                    logger.info("✓ 已建立 MFA 主金鑰")
        _load()
    except (private_dir.PrivateDirError, account_lock.AccountLockError, MasterKeyError) as exc:
        _startup_problem = str(exc)
        logger.error(
            "✗ 兩步驟驗證無法使用：%s。資料夾：%s。請修正後重新啟動服務，"
            "並以服務帳號執行 python -m app.settings_cli mfa-check 確認", exc, private_dir.path(),
        )


def _load() -> _MasterKey:
    try:
        raw = private_dir.read_file(config.MFA_KEY_FILE_NAME, _LABEL)
    except private_dir.PrivateDirError as exc:
        raise MasterKeyError(str(exc)) from exc
    if raw is None:
        raise MasterKeyError(f"找不到{_LABEL}，請重新啟動服務")
    try:
        data = json.loads(raw)
        key, key_id = _unb64(data["key"]), data["key_id"]
        if data["version"] != config.MFA_KEY_FORMAT_VERSION or len(key) != config.MFA_KEY_BYTES or not isinstance(key_id, str) or not key_id:
            raise ValueError
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        raise MasterKeyError(f"{_LABEL}的內容已損壞") from exc
    return _MasterKey(key_id, key)


def problem() -> Optional[str]:
    """主金鑰目前不能使用的原因；可以使用時回傳 None。每次都重新檢查檔案。"""
    try:
        _load()
    except MasterKeyError as exc:
        return str(exc)
    return None


def startup_problem() -> Optional[str]:
    return _startup_problem


def encrypt(plaintext: bytes, user_id: str) -> Dict[str, Any]:
    master = _load()
    nonce = secrets.token_bytes(config.MFA_KEY_NONCE_BYTES)
    return {
        "version": config.MFA_KEY_FORMAT_VERSION, "key_id": master.key_id, "nonce": _b64(nonce),
        "data": _b64(AESGCM(master.key).encrypt(nonce, plaintext, _bound_to(user_id))),
    }


def decrypt(box: Dict[str, Any], user_id: str) -> bytes:
    master = _load()
    try:
        if box["version"] != config.MFA_KEY_FORMAT_VERSION:
            raise ValueError
        if box["key_id"] != master.key_id:
            raise MasterKeyError("驗證器金鑰是以另一把主金鑰加密（例如從別台主機還原的備份）")
        return AESGCM(master.key).decrypt(_unb64(box["nonce"]), _unb64(box["data"]), _bound_to(user_id))
    except (ValueError, KeyError, TypeError, binascii.Error, InvalidTag) as exc:
        raise MasterKeyError("驗證器金鑰無法解密，資料可能遭到修改") from exc


def _bound_to(user_id: str) -> bytes:
    """附加驗證資料：密文搬到別的帳號底下就解不開。"""
    return f"photobooth-mfa-totp:v{config.MFA_KEY_FORMAT_VERSION}:{user_id}".encode("utf-8")
