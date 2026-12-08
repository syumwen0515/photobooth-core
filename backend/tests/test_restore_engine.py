import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app import backup
from app.backup import (
    _MANIFEST_PATH,
    create_backup,
    delete_pre_restore_dir,
    inspect_backup,
    list_pre_restore_dirs,
    restore_backup,
)
from app.backup_crypto import BackupIntegrityError, generate_key, parse_key


@pytest.fixture
def storage(tmp_path):
    root = tmp_path / "storage"
    (root / "incoming").mkdir(parents=True)
    (root / "incoming" / "a.jpg").write_bytes(b"new-photo")
    (root / "photo_codes.json").write_text('{"a.jpg": "ABCDEF"}', encoding="utf-8")
    (root / "accounts.json").write_text('["backup"]', encoding="utf-8")
    return root


@pytest.fixture
def key():
    return parse_key(generate_key())


def test_inspect_reports_summary_without_touching_storage(tmp_path, storage, key):
    path = create_backup(tmp_path / "b.pbbak", storage, encryption_key=key, include_sensitive=False)
    info = inspect_backup(path, key, tmp_path / "work")
    assert info["photo_count"] == 1
    assert info["file_count"] == 2
    assert info["includes_sensitive"] is False
    assert info["sensitive_files"] == []
    assert info["total_bytes"] == len(b"new-photo") + len('{"a.jpg": "ABCDEF"}')
    assert list((tmp_path / "work").iterdir()) == []


def test_inspect_rejects_plain_zip_and_tampering(tmp_path, storage, key):
    plain = create_backup(tmp_path / "plain.zip", storage)
    with pytest.raises(ValueError, match="加密備份"):
        inspect_backup(plain, key, tmp_path / "work")
    encrypted = create_backup(tmp_path / "b.pbbak", storage, encryption_key=key)
    data = bytearray(encrypted.read_bytes())
    data[-5] ^= 1
    encrypted.write_bytes(bytes(data))
    with pytest.raises(BackupIntegrityError):
        inspect_backup(encrypted, key, tmp_path / "work")
    assert list((tmp_path / "work").iterdir()) == []


def test_web_restore_requires_encrypted_file(tmp_path, storage, key):
    plain = create_backup(tmp_path / "plain.zip", storage)
    with pytest.raises(ValueError, match="加密備份"):
        restore_backup(plain, storage, encryption_key=key, require_encrypted=True)


def test_size_guard_aborts_copy(tmp_path, storage):
    archive_path = tmp_path / "liar.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("incoming/x.jpg", b"A" * 5000)
        archive.writestr(_MANIFEST_PATH, "{}")
    real_validate = backup._validate_archive

    def lying_validate(archive):
        members = {info.filename: info for info in archive.infolist()}
        members["incoming/x.jpg"].file_size = 10  # 宣告比實際小
        manifest = {"format_version": 1, "files": {"incoming/x.jpg": {"size": 10, "sha256": "0" * 64}}}
        return members, manifest, {"incoming/x.jpg"}

    with patch.object(backup, "_validate_archive", lying_validate):
        # 實際內容比宣告大：只會讀到宣告大小並驗證失敗，不會寫出多餘資料
        with pytest.raises((ValueError, zipfile.BadZipFile)):
            restore_backup(archive_path, storage)
    assert real_validate is backup._validate_archive
    assert (storage / "incoming" / "a.jpg").read_bytes() == b"new-photo"
    assert not any(p.name.startswith(".storage-restore-") for p in tmp_path.iterdir())


def test_windows_style_rename_failure_falls_back_to_per_entry_swap(tmp_path, storage, key):
    path = create_backup(tmp_path / "b.pbbak", storage, encryption_key=key)
    (storage / "incoming" / "a.jpg").write_bytes(b"current")
    (storage / "incoming" / "extra.jpg").write_bytes(b"extra")
    real_replace = os.replace
    storage_resolved = storage.resolve()

    def locked_replace(src, dst):
        if Path(src).resolve() == storage_resolved:
            raise PermissionError("directory in use")
        return real_replace(src, dst)

    with patch("app.backup.os.replace", locked_replace), patch.object(backup, "_SWAP_RETRY_DELAY_SECONDS", 0):
        previous = restore_backup(path, storage, encryption_key=key)
    assert (storage / "incoming" / "a.jpg").read_bytes() == b"new-photo"
    assert not (storage / "incoming" / "extra.jpg").exists()
    assert (previous / "incoming" / "a.jpg").read_bytes() == b"current"
    assert (previous / "incoming" / "extra.jpg").read_bytes() == b"extra"


def test_per_entry_swap_rolls_back_when_an_entry_is_locked(tmp_path, storage, key):
    path = create_backup(tmp_path / "b.pbbak", storage, encryption_key=key)
    (storage / "incoming" / "a.jpg").write_bytes(b"current")
    real_replace = os.replace
    storage_resolved = storage.resolve()

    def locked_replace(src, dst):
        src_path = Path(src).resolve()
        if src_path == storage_resolved or src_path == storage_resolved / "photo_codes.json":
            raise PermissionError("in use")
        return real_replace(src, dst)

    with patch("app.backup.os.replace", locked_replace), patch.object(backup, "_SWAP_RETRY_DELAY_SECONDS", 0):
        with pytest.raises(PermissionError):
            restore_backup(path, storage, encryption_key=key)
    assert (storage / "incoming" / "a.jpg").read_bytes() == b"current"
    assert (storage / "accounts.json").exists()
    assert not any(p.name.startswith(".storage-pre-restore-") for p in tmp_path.iterdir())


def test_list_and_delete_pre_restore_dirs(tmp_path, storage, key):
    path = create_backup(tmp_path / "b.pbbak", storage, encryption_key=key)
    previous = restore_backup(path, storage, encryption_key=key)
    entries = list_pre_restore_dirs(storage)
    assert [entry["name"] for entry in entries] == [previous.name]
    assert entries[0]["file_count"] == 3
    for bad in ("../storage", "storage", ".storage-pre-restore-x/../../etc", "/etc"):
        with pytest.raises(ValueError):
            delete_pre_restore_dir(bad, storage)
    delete_pre_restore_dir(previous.name, storage)
    assert not previous.exists()
    assert list_pre_restore_dirs(storage) == []
