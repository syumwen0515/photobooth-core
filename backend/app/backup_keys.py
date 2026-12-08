"""備份金鑰的來源與金鑰檔（.pbkey）。

優先順序：環境變數 BACKUP_ENCRYPTION_KEY → 伺服器上的金鑰檔（BACKUP_KEY_FILE，位於 storage 之外，
不會被備份）。金鑰檔可由後台產生或匯入，內容也就是管理員下載保存的那份檔案。
已設定金鑰時不允許從網頁覆蓋，避免舊備份全部無法還原。
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.config import BACKUP_KEY_FILE_MAX_BYTES
from app.backup_crypto import BackupKeyError, generate_key, key_id, parse_key

KEY_FILE_FORMAT = "photobooth-backup-key"
KEY_FILE_VERSION = 1
SOURCE_ENV = "env"
SOURCE_FILE = "file"


@dataclass
class KeyStatus:
    key: Optional[bytes]
    source: Optional[str]
    error: Optional[str]
    key_id: Optional[str] = None
    created_at: Optional[str] = None

    def public(self) -> dict:
        return {
            "configured": self.key is not None,
            "source": self.source,
            "error": self.error,
            "key_id": self.key_id,
            "created_at": self.created_at,
        }


def key_fingerprint(key: bytes) -> str:
    return key_id(key).hex()


def build_key_file(key: bytes, created_at: Optional[str] = None) -> bytes:
    payload = {
        "format": KEY_FILE_FORMAT,
        "version": KEY_FILE_VERSION,
        "key": base64.urlsafe_b64encode(key).decode("ascii"),
        "key_id": key_fingerprint(key),
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "note": "拍貼機備份金鑰：遺失就無法還原任何加密備份，請與備份檔分開保存。",
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def parse_key_file(content: bytes) -> tuple[bytes, Optional[str]]:
    """解析金鑰檔，回傳 (金鑰, 建立時間)；格式錯誤時拋出 BackupKeyError。"""
    if len(content) > BACKUP_KEY_FILE_MAX_BYTES:
        raise BackupKeyError("金鑰檔過大，不是有效的拍貼機金鑰檔")
    try:
        payload = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupKeyError("不是有效的拍貼機金鑰檔") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("format") != KEY_FILE_FORMAT
        or payload.get("version") != KEY_FILE_VERSION
        or not isinstance(payload.get("key"), str)
    ):
        raise BackupKeyError("不是有效的拍貼機金鑰檔")
    key = parse_key(payload["key"])
    expected_id = payload.get("key_id")
    if expected_id is not None and expected_id != key_fingerprint(key):
        raise BackupKeyError("金鑰檔內容已損毀（金鑰編號不符）")
    created_at = payload.get("created_at") if isinstance(payload.get("created_at"), str) else None
    return key, created_at


def resolve_key(env_value: str, key_file: Path) -> KeyStatus:
    if env_value:
        try:
            key = parse_key(env_value)
        except BackupKeyError as exc:
            return KeyStatus(None, SOURCE_ENV, str(exc))
        return KeyStatus(key, SOURCE_ENV, None, key_fingerprint(key))
    try:
        content = key_file.read_bytes()
    except FileNotFoundError:
        return KeyStatus(None, None, None)
    except OSError as exc:
        return KeyStatus(None, SOURCE_FILE, f"無法讀取金鑰檔: {exc}")
    try:
        key, created_at = parse_key_file(content)
    except BackupKeyError as exc:
        return KeyStatus(None, SOURCE_FILE, f"金鑰檔錯誤: {exc}")
    return KeyStatus(key, SOURCE_FILE, None, key_fingerprint(key), created_at)


def save_new_key_file(key_file: Path, content: bytes) -> None:
    """寫入金鑰檔；檔案已存在時拒絕（不覆蓋既有金鑰）。"""
    key_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=key_file.parent, prefix=f".{key_file.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # os.link 在目標已存在時失敗，確保不會覆蓋（Windows／Linux 皆同）
            os.link(temporary, key_file)
        except FileExistsError as exc:
            raise BackupKeyError("伺服器已有備份金鑰，不能覆蓋") from exc
        except OSError:
            # 不支援 hard link 的檔案系統：退回 exclusive create
            try:
                target = key_file.open("xb")
            except FileExistsError as exc:
                raise BackupKeyError("伺服器已有備份金鑰，不能覆蓋") from exc
            with target:
                os.chmod(key_file, 0o600)
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def generate_key_file_content() -> bytes:
    return build_key_file(parse_key(generate_key()))
