"""備份檔的串流認證加密（AES-256-GCM 分段，STREAM 構造）。

檔案格式（所有整數為 big-endian）：

    header  = MAGIC(8) | version(1) | chunk_size(4) | key_id(8) | salt(32)
    chunk_i = AES-256-GCM(file_key, nonce_i, plaintext_i, aad=header | final_flag)

- file_key = HKDF-SHA256(master_key, salt)，每個檔案都不同，因此 nonce 可用計數器。
- nonce_i  = 4 個 0 byte | i（8 bytes），分段順序被調換就無法解密。
- 最後一段 final_flag = 1（可能是只有 tag 的空段），截斷檔案會解密失敗。
- header 本身是每一段的 AAD，改動格式欄位也會解密失敗。

任何一個位元被修改、檔案被截斷或重新壓縮，都會在解密時被拒絕。

master_key 是「每份備份專屬」的隨機金鑰，與備份一起下載成 .pbkey 金鑰檔；
key_id 讓配錯的金鑰檔在讀取 header 時就被拒絕。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import struct
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"PBBAKENC"
FORMAT_VERSION = 1
KEY_BYTES = 32
SALT_BYTES = 32
KEY_ID_BYTES = 8
TAG_BYTES = 16
DEFAULT_CHUNK_SIZE = 1024 * 1024
MAX_CHUNK_SIZE = 16 * 1024 * 1024
_HEADER_STRUCT = struct.Struct(f">{len(MAGIC)}sBI{KEY_ID_BYTES}s{SALT_BYTES}s")
HEADER_SIZE = _HEADER_STRUCT.size
_KDF_INFO = b"photobooth-backup v1 file key"
_KEY_ID_INFO = b"photobooth-backup v1 key id"


class BackupKeyError(ValueError):
    """缺少金鑰、金鑰（檔）格式錯誤，或與備份檔不是同一組。"""


class BackupIntegrityError(ValueError):
    """備份檔已損毀、被截斷或被修改。"""


def generate_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(KEY_BYTES)).decode("ascii")


def new_backup_key() -> bytes:
    """每份備份專屬的隨機金鑰。"""
    return os.urandom(KEY_BYTES)


def parse_key(value: str) -> bytes:
    text = (value or "").strip()
    if not text:
        raise BackupKeyError("缺少備份金鑰")
    padded = text + "=" * (-len(text) % 4)
    try:
        if "-" in text or "_" in text:
            key = base64.urlsafe_b64decode(padded)
        else:
            key = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BackupKeyError("備份金鑰不是有效的 base64") from exc
    if len(key) != KEY_BYTES:
        raise BackupKeyError("備份金鑰必須是 32 bytes（base64 編碼後 44 個字元）")
    return key


def key_id(master_key: bytes) -> bytes:
    return hmac.new(master_key, _KEY_ID_INFO, hashlib.sha256).digest()[:KEY_ID_BYTES]


def _file_cipher(master_key: bytes, salt: bytes) -> AESGCM:
    file_key = HKDF(
        algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt, info=_KDF_INFO,
    ).derive(master_key)
    return AESGCM(file_key)


def _nonce(index: int) -> bytes:
    return b"\x00\x00\x00\x00" + index.to_bytes(8, "big")


def is_encrypted_file(path: Path) -> bool:
    with path.open("rb") as source:
        return source.read(len(MAGIC)) == MAGIC


class EncryptingWriter:
    """可寫入的串流：明文分段加密後寫入 sink；必須呼叫 close() 寫出最後一段。

    不支援 seek/tell，zipfile 會自動改用 data descriptor 模式寫入。
    """

    def __init__(self, sink: BinaryIO, master_key: bytes, chunk_size: int = DEFAULT_CHUNK_SIZE):
        if not 0 < chunk_size <= MAX_CHUNK_SIZE:
            raise ValueError("chunk_size 無效")
        salt = os.urandom(SALT_BYTES)
        self._header = _HEADER_STRUCT.pack(MAGIC, FORMAT_VERSION, chunk_size, key_id(master_key), salt)
        self._cipher = _file_cipher(master_key, salt)
        self._sink = sink
        self._chunk_size = chunk_size
        self._buffer = bytearray()
        self._index = 0
        self._closed = False
        self.bytes_written = 0
        self._emit(self._header)

    def _emit(self, data: bytes) -> None:
        self._sink.write(data)
        self.bytes_written += len(data)

    def _seal(self, plaintext: bytes, final: bool) -> None:
        aad = self._header + (b"\x01" if final else b"\x00")
        self._emit(self._cipher.encrypt(_nonce(self._index), plaintext, aad))
        self._index += 1

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        if self._closed:
            raise ValueError("寫入已關閉的加密串流")
        view = memoryview(data).cast("B")
        self._buffer += view
        # 保留至少一段在緩衝區，確保最後一段一定能標記為 final
        while len(self._buffer) > self._chunk_size:
            self._seal(bytes(self._buffer[:self._chunk_size]), final=False)
            del self._buffer[:self._chunk_size]
        return len(view)

    def flush(self) -> None:
        self._sink.flush()

    def close(self) -> None:
        if self._closed:
            return
        self._seal(bytes(self._buffer), final=True)
        self._buffer.clear()
        self._closed = True
        self._sink.flush()

    def __enter__(self) -> "EncryptingWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.close()
        else:
            self._closed = True


def _read_header(source: BinaryIO, master_key: bytes) -> tuple[bytes, int, AESGCM]:
    header = source.read(HEADER_SIZE)
    if len(header) != HEADER_SIZE:
        raise BackupIntegrityError("備份檔不完整或不是加密備份")
    magic, version, chunk_size, file_key_id, salt = _HEADER_STRUCT.unpack(header)
    if magic != MAGIC:
        raise BackupIntegrityError("不是拍貼機加密備份檔")
    if version != FORMAT_VERSION:
        raise BackupIntegrityError("不支援的加密備份版本")
    if not 0 < chunk_size <= MAX_CHUNK_SIZE:
        raise BackupIntegrityError("加密備份標頭已損毀")
    if not hmac.compare_digest(file_key_id, key_id(master_key)):
        raise BackupKeyError("金鑰檔與備份檔不是同一組，請選擇建立這份備份時一起下載的金鑰檔")
    return header, chunk_size, _file_cipher(master_key, salt)


def decrypt_stream(source: BinaryIO, sink: BinaryIO, master_key: bytes) -> int:
    """解密並驗證整個串流，回傳明文 bytes 數。

    明文會在驗證過程中寫入 sink；呼叫端必須在本函式成功返回後才使用 sink 的內容，
    失敗時應丟棄 sink（decrypt_file 會自動處理）。
    """
    header, chunk_size, cipher = _read_header(source, master_key)
    block_size = chunk_size + TAG_BYTES
    index = 0
    total = 0
    block = source.read(block_size)
    while True:
        if len(block) < TAG_BYTES:
            raise BackupIntegrityError("備份檔已被截斷或修改")
        following = source.read(block_size) if len(block) == block_size else b""
        final = not following
        aad = header + (b"\x01" if final else b"\x00")
        try:
            plaintext = cipher.decrypt(_nonce(index), block, aad)
        except InvalidTag as exc:
            raise BackupIntegrityError("備份檔驗證失敗：檔案已損毀、被截斷或被修改") from exc
        sink.write(plaintext)
        total += len(plaintext)
        index += 1
        if final:
            return total
        block = following


def decrypt_file(source_path: Path, destination: Path, master_key: bytes) -> int:
    """解密到 destination（不可已存在）；失敗時刪除不完整的明文。"""
    try:
        with source_path.open("rb") as source, destination.open("xb") as sink:
            os.chmod(destination, 0o600)
            return decrypt_stream(source, sink, master_key)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
