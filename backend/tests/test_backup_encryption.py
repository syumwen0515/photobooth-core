import base64
import io
import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from app import backup_crypto
from app.backup import _MANIFEST_PATH, create_backup, restore_backup
from app.backup_crypto import (
    BackupIntegrityError,
    BackupKeyError,
    EncryptingWriter,
    decrypt_stream,
    new_backup_key,
    parse_key,
)


def _encrypt(data: bytes, key: bytes, chunk_size: int) -> bytes:
    sink = io.BytesIO()
    with EncryptingWriter(sink, key, chunk_size=chunk_size) as writer:
        writer.write(data)
    return sink.getvalue()


def _decrypt(blob: bytes, key: bytes) -> bytes:
    out = io.BytesIO()
    decrypt_stream(io.BytesIO(blob), out, key)
    return out.getvalue()


class StreamEncryptionTests(unittest.TestCase):
    def setUp(self):
        self.key = new_backup_key()

    def test_round_trip_for_various_sizes(self):
        for size in (0, 1, 15, 16, 17, 32, 33, 100):
            data = bytes(i % 251 for i in range(size))
            with self.subTest(size=size):
                self.assertEqual(_decrypt(_encrypt(data, self.key, 16), self.key), data)

    def test_any_bit_flip_is_rejected(self):
        blob = _encrypt(b"photo-bytes" * 10, self.key, 16)
        for position in range(len(blob)):
            tampered = bytearray(blob)
            tampered[position] ^= 0x01
            with self.subTest(position=position):
                with self.assertRaises((BackupIntegrityError, BackupKeyError)):
                    _decrypt(bytes(tampered), self.key)

    def test_truncation_at_chunk_boundary_is_rejected(self):
        blob = _encrypt(b"a" * 64, self.key, 16)
        block = 16 + backup_crypto.TAG_BYTES
        for chunks in range(0, 4):
            with self.subTest(chunks=chunks):
                with self.assertRaises(BackupIntegrityError):
                    _decrypt(blob[: backup_crypto.HEADER_SIZE + block * chunks], self.key)

    def test_appended_data_and_reordered_chunks_are_rejected(self):
        blob = _encrypt(b"a" * 16 + b"b" * 16 + b"c", self.key, 16)
        with self.assertRaises(BackupIntegrityError):
            _decrypt(blob + b"\x00" * 40, self.key)
        header = backup_crypto.HEADER_SIZE
        block = 16 + backup_crypto.TAG_BYTES
        first, second = blob[header:header + block], blob[header + block:header + 2 * block]
        swapped = blob[:header] + second + first + blob[header + 2 * block:]
        with self.assertRaises(BackupIntegrityError):
            _decrypt(swapped, self.key)

    def test_wrong_key_is_reported(self):
        blob = _encrypt(b"secret", self.key, 16)
        with self.assertRaisesRegex(BackupKeyError, "不是同一組"):
            _decrypt(blob, new_backup_key())

    def test_parse_key_validates_length_and_format(self):
        key = new_backup_key()
        self.assertEqual(parse_key(base64.urlsafe_b64encode(key).decode("ascii")), key)
        with self.assertRaises(BackupKeyError):
            parse_key("")
        with self.assertRaises(BackupKeyError):
            parse_key("not base64!!")
        with self.assertRaises(BackupKeyError):
            parse_key("c2hvcnQ=")


class EncryptedBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.storage = self.root / "storage"
        (self.storage / "incoming").mkdir(parents=True)
        (self.storage / "thumbs").mkdir()
        (self.storage / "incoming" / "photo.jpg").write_bytes(b"photo-data" * 1000)
        (self.storage / "accounts.json").write_text('["backup-accounts"]', encoding="utf-8")
        (self.storage / "line_config.json").write_text('{"token": "line"}', encoding="utf-8")
        (self.storage / "ngrok_config.json").write_text('{"token": "ngrok"}', encoding="utf-8")
        (self.storage / "index_text.json").write_text("{}", encoding="utf-8")
        self.key = new_backup_key()

    def tearDown(self):
        self.tmp.cleanup()

    def test_encrypted_backup_has_no_plaintext_and_restores(self):
        backup_path = create_backup(self.root / "b.pbbak", self.storage, encryption_key=self.key)
        raw = backup_path.read_bytes()
        self.assertTrue(raw.startswith(backup_crypto.MAGIC))
        self.assertNotIn(b"photo-data", raw)
        self.assertNotIn(b"incoming/photo.jpg", raw)
        self.assertNotIn(b"backup-accounts", raw)

        target = self.root / "restored"
        restore_backup(backup_path, target, encryption_key=self.key)
        self.assertEqual((target / "incoming" / "photo.jpg").read_bytes(), b"photo-data" * 1000)
        self.assertEqual((target / "accounts.json").read_text(encoding="utf-8"), '["backup-accounts"]')
        self.assertEqual(list(self.root.glob(".restored-restore-*")), [])

    def test_restore_requires_key_and_rejects_modification(self):
        backup_path = create_backup(self.root / "b.pbbak", self.storage, encryption_key=self.key)
        with self.assertRaisesRegex(BackupKeyError, "加密備份"):
            restore_backup(backup_path, self.storage)
        tampered = bytearray(backup_path.read_bytes())
        tampered[len(tampered) // 2] ^= 0xFF
        tampered_path = self.root / "tampered.pbbak"
        tampered_path.write_bytes(bytes(tampered))
        with self.assertRaises(BackupIntegrityError):
            restore_backup(tampered_path, self.storage, encryption_key=self.key)
        self.assertEqual((self.storage / "incoming" / "photo.jpg").read_bytes(), b"photo-data" * 1000)
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".storage-restore")], [])

    def test_decrypt_then_rezip_cannot_be_restored_as_encrypted(self):
        """解開再重新壓縮的檔案不再是有效的加密備份。"""
        backup_path = create_backup(self.root / "b.pbbak", self.storage, encryption_key=self.key)
        plain = io.BytesIO()
        with backup_path.open("rb") as source:
            decrypt_stream(source, plain, self.key)
        rezipped = self.root / "rezipped.pbbak"
        rezipped.write_bytes(backup_crypto.MAGIC + plain.getvalue())
        with self.assertRaises(BackupIntegrityError):
            restore_backup(rezipped, self.storage, encryption_key=self.key)

    def test_excluding_sensitive_files_keeps_current_credentials_on_restore(self):
        backup_path = create_backup(
            self.root / "b.pbbak", self.storage, encryption_key=self.key, include_sensitive=False,
        )
        plain = io.BytesIO()
        with backup_path.open("rb") as source:
            decrypt_stream(source, plain, self.key)
        with zipfile.ZipFile(plain) as archive:
            names = set(archive.namelist())
            manifest = json.loads(archive.read(_MANIFEST_PATH))
        self.assertIn("incoming/photo.jpg", names)
        self.assertIn("index_text.json", names)
        for name in ("accounts.json", "line_config.json", "ngrok_config.json"):
            self.assertNotIn(name, names)
        self.assertFalse(manifest["includes_sensitive"])
        self.assertEqual(
            sorted(manifest["excluded_sensitive"]),
            ["accounts.json", "line_config.json", "ngrok_config.json"],
        )

        target = self.root / "target"
        (target / "incoming").mkdir(parents=True)
        (target / "accounts.json").write_text('["current-accounts"]', encoding="utf-8")
        restore_backup(backup_path, target, encryption_key=self.key)
        self.assertEqual((target / "accounts.json").read_text(encoding="utf-8"), '["current-accounts"]')
        self.assertFalse((target / "line_config.json").exists())
        self.assertTrue((target / "incoming" / "photo.jpg").exists())

    def test_progress_is_reported(self):
        calls = []
        create_backup(
            self.root / "b.pbbak", self.storage, encryption_key=self.key,
            progress=lambda done, total: calls.append((done, total)),
        )
        self.assertTrue(calls)
        self.assertEqual(calls[-1][0], calls[-1][1])


if __name__ == "__main__":
    unittest.main()
