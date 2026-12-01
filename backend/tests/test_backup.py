import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from app.backup import _MANIFEST_PATH, create_backup, restore_backup


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.storage = self.root / "storage"
        (self.storage / "incoming").mkdir(parents=True)
        (self.storage / "thumbs").mkdir()
        (self.storage / "incoming" / "photo.jpg").write_bytes(b"photo-data")
        (self.storage / "accounts.json").write_text("[]", encoding="utf-8")
        (self.storage / "thumbs" / "cache.webp").write_bytes(b"cache")

    def tearDown(self):
        self.tmp.cleanup()

    def test_backup_restore_verifies_files_and_skips_thumbnails(self):
        backup = create_backup(self.root / "export.zip", self.storage)
        target = self.root / "restored-storage"
        (target / "incoming").mkdir(parents=True)
        (target / "incoming" / "old.jpg").write_bytes(b"old")

        previous = restore_backup(backup, target)

        self.assertEqual((target / "incoming" / "photo.jpg").read_bytes(), b"photo-data")
        self.assertEqual((target / "accounts.json").read_text(encoding="utf-8"), "[]")
        self.assertFalse((target / "thumbs").exists())
        self.assertIsNotNone(previous)
        self.assertEqual((previous / "incoming" / "old.jpg").read_bytes(), b"old")

    def test_restore_rejects_unsafe_paths_without_changing_storage(self):
        archive_path = self.root / "unsafe.zip"
        manifest = {
            "format_version": 1,
            "files": {"../escape.txt": {"size": 4, "sha256": "0" * 64}},
        }
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("../escape.txt", b"evil")
            archive.writestr(_MANIFEST_PATH, json.dumps(manifest))

        with self.assertRaisesRegex(ValueError, "不安全的路徑"):
            restore_backup(archive_path, self.storage)

        self.assertEqual((self.storage / "incoming" / "photo.jpg").read_bytes(), b"photo-data")
        self.assertFalse((self.root / "escape.txt").exists())

    def test_backup_must_be_outside_storage(self):
        with self.assertRaisesRegex(ValueError, "storage 目錄之外"):
            create_backup(self.storage / "nested.zip", self.storage)


if __name__ == "__main__":
    unittest.main()
