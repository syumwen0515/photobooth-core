"""每份備份專屬金鑰的 .pbkey 金鑰檔格式。

建立加密備份時會產生一把新的隨機金鑰，與 .pbbak 一起交給管理員；伺服器不保存。
還原時必須同時提供備份檔與「同一組」金鑰檔（以 key_id 比對）。
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.backup_crypto import BackupKeyError, key_id, parse_key
from app.config import BACKUP_KEY_FILE_MAX_BYTES

KEY_FILE_FORMAT = "photobooth-backup-key"
KEY_FILE_VERSION = 1


def key_fingerprint(key: bytes) -> str:
    return key_id(key).hex()


def build_key_file(key: bytes, created_at: Optional[str] = None, backup_file: Optional[str] = None) -> bytes:
    payload = {
        "format": KEY_FILE_FORMAT,
        "version": KEY_FILE_VERSION,
        "key": base64.urlsafe_b64encode(key).decode("ascii"),
        "key_id": key_fingerprint(key),
        "backup_file": backup_file,
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "note": "拍貼機備份金鑰：只能還原同一組的備份檔，遺失就無法還原，請與備份檔分開保存。",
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


def save_new_key_file(key_file: Path, content: bytes) -> None:
    """寫入金鑰檔（權限 0600）；檔案已存在時拒絕，不覆蓋。"""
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
            raise BackupKeyError(f"金鑰檔已存在，不會覆蓋: {key_file}") from exc
        except OSError:
            # 不支援 hard link 的檔案系統：退回 exclusive create
            try:
                target = key_file.open("xb")
            except FileExistsError as exc:
                raise BackupKeyError(f"金鑰檔已存在，不會覆蓋: {key_file}") from exc
            try:
                with target:
                    os.chmod(key_file, 0o600)
                    target.write(content)
                    target.flush()
                    os.fsync(target.fileno())
            except BaseException:  # 寫到一半的金鑰檔不可留下：看起來像有效的金鑰，也會擋住下次使用同一個檔名
                key_file.unlink(missing_ok=True)
                raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
