import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import auth, main
from app.backup_crypto import BackupKeyError, generate_key, parse_key
from app.backup_keys import (
    SOURCE_ENV, SOURCE_FILE, build_key_file, key_fingerprint, parse_key_file, resolve_key, save_new_key_file,
)

ROUTE = main.API_ADMIN_BACKUP_KEY_ROUTE


# ---------- 金鑰檔格式 ----------

def test_key_file_round_trip():
    key = parse_key(generate_key())
    parsed, created_at = parse_key_file(build_key_file(key, "2026-12-08T00:00:00+00:00"))
    assert parsed == key
    assert created_at == "2026-12-08T00:00:00+00:00"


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
    payload = json.loads(build_key_file(parse_key(generate_key())))
    payload["key_id"] = "00" * 8
    with pytest.raises(BackupKeyError, match="金鑰編號不符"):
        parse_key_file(json.dumps(payload).encode())


def test_save_refuses_overwrite(tmp_path):
    target = tmp_path / "k.pbkey"
    first = build_key_file(parse_key(generate_key()))
    save_new_key_file(target, first)
    with pytest.raises(BackupKeyError):
        save_new_key_file(target, build_key_file(parse_key(generate_key())))
    assert target.read_bytes() == first
    assert [p.name for p in tmp_path.iterdir()] == ["k.pbkey"]  # 沒有殘留暫存檔


def test_env_takes_precedence_over_file(tmp_path):
    target = tmp_path / "k.pbkey"
    file_key = parse_key(generate_key())
    save_new_key_file(target, build_key_file(file_key))
    env_text = generate_key()
    status = resolve_key(env_text, target)
    assert status.source == SOURCE_ENV and status.key == parse_key(env_text)
    status = resolve_key("", target)
    assert status.source == SOURCE_FILE and status.key == file_key
    assert status.key_id == key_fingerprint(file_key)
    assert resolve_key("", tmp_path / "none.pbkey").key is None


def test_corrupt_key_file_reports_error(tmp_path):
    target = tmp_path / "k.pbkey"
    target.write_text("garbage", encoding="utf-8")
    status = resolve_key("", target)
    assert status.key is None and status.error and status.source == SOURCE_FILE


# ---------- 後台 API ----------

@pytest.fixture
def key_file(tmp_path):
    target = tmp_path / "keys" / "backup-key.pbkey"
    auth._sessions.clear()
    with patch.object(main, "BACKUP_ENCRYPTION_KEY", ""), patch.object(main, "BACKUP_KEY_FILE", target):
        yield target
    auth._sessions.clear()


def _client(username="admin"):
    client = TestClient(main.app)
    client.cookies.set(main.SESSION_COOKIE_NAME, auth.create_session(username))
    csrf = client.get("/api/auth/csrf").json()["token"]
    return client, {"X-CSRF-Token": csrf}


def test_generate_saves_file_and_downloads_it(key_file):
    client, headers = _client()
    assert client.get(ROUTE).json()["key"]["configured"] is False
    with patch.object(auth, "verify_credentials", return_value=True):
        response = client.post(f"{ROUTE}/generate", json={"password": "pw"}, headers=headers)
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    assert ".pbkey" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    key, _ = parse_key_file(response.content)
    assert key_file.read_bytes() == response.content
    status = client.get(ROUTE).json()["key"]
    assert status == {**status, "configured": True, "source": SOURCE_FILE, "key_id": key_fingerprint(key)}
    # 備份狀態與建立備份都改用金鑰檔
    assert client.get(f"{main.API_ADMIN_BACKUP_ROUTE}/status").json()["key_configured"] is True

    with patch.object(auth, "verify_credentials", return_value=True):
        again = client.post(f"{ROUTE}/generate", json={"password": "pw"}, headers=headers)
        imported = client.post(f"{ROUTE}/import", json={"password": "pw", "content": response.text}, headers=headers)
        exported = client.post(f"{ROUTE}/export", json={"password": "pw"}, headers=headers)
    assert again.status_code == 409
    assert imported.status_code == 409
    assert key_file.read_bytes() == response.content
    assert parse_key_file(exported.content)[0] == key


def test_import_key_file(key_file):
    key = parse_key(generate_key())
    client, headers = _client()
    with patch.object(auth, "verify_credentials", return_value=True):
        bad = client.post(f"{ROUTE}/import", json={"password": "pw", "content": "nope"}, headers=headers)
        assert bad.status_code == 400 and not key_file.exists()
        ok = client.post(f"{ROUTE}/import", json={"password": "pw", "content": build_key_file(key).decode()},
                         headers=headers)
    assert ok.status_code == 200
    assert ok.json()["key"]["key_id"] == key_fingerprint(key)
    assert main._backup_key_status()[0] == key


def test_env_key_blocks_web_changes_but_can_be_exported(key_file):
    env_text = generate_key()
    client, headers = _client()
    with patch.object(main, "BACKUP_ENCRYPTION_KEY", env_text), \
            patch.object(auth, "verify_credentials", return_value=True):
        status = client.get(ROUTE).json()["key"]
        generated = client.post(f"{ROUTE}/generate", json={"password": "pw"}, headers=headers)
        exported = client.post(f"{ROUTE}/export", json={"password": "pw"}, headers=headers)
    assert status["source"] == SOURCE_ENV
    assert generated.status_code == 409 and not key_file.exists()
    assert parse_key_file(exported.content)[0] == parse_key(env_text)


def test_corrupt_key_file_blocks_generate(key_file):
    key_file.parent.mkdir(parents=True)
    key_file.write_text("garbage", encoding="utf-8")
    client, headers = _client()
    with patch.object(auth, "verify_credentials", return_value=True):
        response = client.post(f"{ROUTE}/generate", json={"password": "pw"}, headers=headers)
    assert response.status_code == 409
    assert key_file.read_text(encoding="utf-8") == "garbage"


def test_key_routes_require_super_admin_password_and_csrf(key_file):
    client, headers = _client()
    assert client.post(f"{ROUTE}/generate", json={"password": "pw"}).status_code == 403  # 缺 CSRF
    with patch.object(auth, "verify_credentials", return_value=False):
        assert client.post(f"{ROUTE}/generate", json={"password": "x"}, headers=headers).status_code == 403
        assert client.post(f"{ROUTE}/export", json={"password": "x"}, headers=headers).status_code == 403
    assert not key_file.exists()
    with patch.object(auth, "verify_credentials", return_value=True):
        assert client.post(f"{ROUTE}/export", json={"password": "pw"}, headers=headers).status_code == 404

    other, other_headers = _client("staff")
    assert other.get(ROUTE).status_code == 403
    with patch.object(auth, "verify_credentials", return_value=True):
        assert other.post(f"{ROUTE}/generate", json={"password": "pw"}, headers=other_headers).status_code == 403
    assert not key_file.exists()
    assert TestClient(main.app).get(ROUTE).status_code == 401


def test_key_file_inside_storage_is_rejected(tmp_path):
    with patch.object(main, "BACKUP_ENCRYPTION_KEY", ""), \
            patch.object(main, "BACKUP_KEY_FILE", main.STORAGE_DIR / "backup-key.pbkey"):
        key, error = main._backup_key_status()
    assert key is None and "storage" in error
