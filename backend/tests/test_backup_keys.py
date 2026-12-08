import json
import sys
import pytest

from app.backup_crypto import BackupKeyError, new_backup_key
from app.backup_keys import build_key_file, key_fingerprint, parse_key_file, save_new_key_file

def test_key_file_round_trip():
    key = new_backup_key()
    content = build_key_file(key, "2026-12-08T00:00:00+00:00", backup_file="b.pbbak")
    parsed, created_at = parse_key_file(content)
    assert parsed == key
    assert created_at == "2026-12-08T00:00:00+00:00"
    payload = json.loads(content)
    assert payload["backup_file"] == "b.pbbak" and payload["key_id"] == key_fingerprint(key)


@pytest.mark.parametrize("content", [
    b"not json",
    b"[]",
    json.dumps({"format": "other", "version": 1, "key": "x"}).encode(),
    json.dumps({"format": "photobooth-backup-key", "version": 2, "key": "x"}).encode(),
    json.dumps({"format": "photobooth-backup-key", "version": 1, "key": "c2hvcnQ="}).encode(),
    b"{" + b" " * 5000 + b"}",
])
def test_invalid_key_files_rejected(content):
    with pytest.raises(BackupKeyError):
        parse_key_file(content)


def test_tampered_key_id_rejected():
    payload = json.loads(build_key_file(new_backup_key()))
    payload["key_id"] = "00" * 8
    with pytest.raises(BackupKeyError, match="金鑰編號不符"):
        parse_key_file(json.dumps(payload).encode())


def test_save_refuses_overwrite(tmp_path):
    target = tmp_path / "k.pbkey"
    first = build_key_file(new_backup_key())
    save_new_key_file(target, first)
    with pytest.raises(BackupKeyError):
        save_new_key_file(target, build_key_file(new_backup_key()))
    assert target.read_bytes() == first
    assert [p.name for p in tmp_path.iterdir()] == ["k.pbkey"]  # 沒有殘留暫存檔


def test_cli_encrypt_writes_matching_key_file_and_restore_needs_it(tmp_path, monkeypatch):
    from app import backup

    storage = tmp_path / "storage"
    (storage / "incoming").mkdir(parents=True)
    (storage / "incoming" / "a.jpg").write_bytes(b"jpeg")
    monkeypatch.setattr(backup, "STORAGE_DIR", storage)
    destination = tmp_path / "out" / "b.pbbak"
    monkeypatch.setattr(sys, "argv", ["backup", "create", str(destination), "--encrypt"])
    assert backup.main() == 0
    key_path = destination.with_suffix(".pbkey")
    key, _ = parse_key_file(key_path.read_bytes())
    assert json.loads(key_path.read_bytes())["backup_file"] == "b.pbbak"

    # 同名金鑰檔已存在時拒絕，不會產生無法還原的備份
    second = tmp_path / "out" / "b2.pbbak"
    save_new_key_file(second.with_suffix(".pbkey"), build_key_file(new_backup_key()))
    monkeypatch.setattr(sys, "argv", ["backup", "create", str(second), "--encrypt"])
    with pytest.raises(SystemExit):
        backup.main()
    assert not second.exists()

    monkeypatch.setattr(sys, "argv", ["backup", "restore", str(destination)])
    with pytest.raises(SystemExit):
        backup.main()  # 缺金鑰檔
    (storage / "incoming" / "a.jpg").unlink()
    monkeypatch.setattr(sys, "argv", ["backup", "restore", str(destination), "--key", str(key_path)])
    assert backup.main() == 0
    assert (storage / "incoming" / "a.jpg").read_bytes() == b"jpeg"
