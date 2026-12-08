import io
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import auth, main
from app.backup_crypto import decrypt_stream, generate_key, parse_key
from app.backup_jobs import BackupJobManager

ROUTE = main.API_ADMIN_BACKUP_ROUTE


@pytest.fixture
def env(tmp_path):
    storage = tmp_path / "storage"
    (storage / "incoming").mkdir(parents=True)
    (storage / "incoming" / "a.jpg").write_bytes(b"jpeg" * 100)
    (storage / "accounts.json").write_text('["hash"]', encoding="utf-8")
    (storage / "line_config.json").write_text('{"secret": 1}', encoding="utf-8")
    manager = BackupJobManager(
        tmp_path / "work", storage, ttl_seconds=60, free_space_margin=0,
        filename_prefix="photobooth-backup", extension=".pbbak",
    )
    key_text = generate_key()
    auth._sessions.clear()
    with patch.object(main, "_backup_jobs", manager), patch.object(main, "BACKUP_ENCRYPTION_KEY", key_text), \
            patch.object(main, "BACKUP_KEY_FILE", tmp_path / "missing.pbkey"):
        yield tmp_path, manager, parse_key(key_text)
    auth._sessions.clear()


def _client(username="admin"):
    client = TestClient(main.app)
    client.cookies.set(main.SESSION_COOKIE_NAME, auth.create_session(username))
    csrf = client.get("/api/auth/csrf").json()["token"]
    return client, {"X-CSRF-Token": csrf}


def _wait_ready(client, job_id):
    for _ in range(200):
        job = client.get(f"{ROUTE}/{job_id}").json()["job"]
        if job["state"] != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("backup did not finish")


def _plain_names(blob, key):
    plain = io.BytesIO()
    decrypt_stream(io.BytesIO(blob), plain, key)
    with zipfile.ZipFile(plain) as archive:
        return set(archive.namelist())


def test_super_admin_can_create_and_download_once(env):
    tmp_path, manager, key = env
    client, headers = _client()
    status = client.get(f"{ROUTE}/status").json()
    assert status["key_configured"] is True and status["job"] is None

    with patch.object(auth, "verify_credentials", return_value=True):
        response = client.post(ROUTE, json={"password": "pw"}, headers=headers)
    assert response.status_code == 200
    job = _wait_ready(client, response.json()["job"]["id"])
    assert job["state"] == "ready"
    assert job["filename"].endswith("-no-credentials.pbbak")

    download = client.get(f"{ROUTE}/{job['id']}/download")
    assert download.status_code == 200
    assert "attachment" in download.headers["content-disposition"]
    assert download.headers["cache-control"] == "no-store"
    names = _plain_names(download.content, key)
    assert "incoming/a.jpg" in names
    assert "accounts.json" not in names and "line_config.json" not in names
    # 一次性：下載後檔案刪除、連結失效
    assert client.get(f"{ROUTE}/{job['id']}/download").status_code == 404
    assert not any((tmp_path / "work").rglob("*.pbbak"))


def test_include_sensitive_option(env):
    _, _, key = env
    client, headers = _client()
    with patch.object(auth, "verify_credentials", return_value=True):
        job_id = client.post(ROUTE, json={"password": "pw", "include_sensitive": True}, headers=headers).json()["job"]["id"]
    job = _wait_ready(client, job_id)
    assert job["filename"].endswith("-full.pbbak")
    names = _plain_names(client.get(f"{ROUTE}/{job_id}/download").content, key)
    assert {"accounts.json", "line_config.json"} <= names


def test_requires_password_super_admin_csrf_and_key(env):
    client, headers = _client()
    assert client.post(ROUTE, json={"password": "pw"}).status_code == 403  # 缺 CSRF
    with patch.object(auth, "verify_credentials", return_value=False):
        response = client.post(ROUTE, json={"password": "wrong"}, headers=headers)
    assert response.status_code == 403 and response.json()["detail"] == "密碼錯誤"

    staff, staff_headers = _client("staff")
    with patch.object(auth, "verify_credentials", return_value=True):
        assert staff.post(ROUTE, json={"password": "pw"}, headers=staff_headers).status_code == 403
    assert staff.get(f"{ROUTE}/status").status_code == 403

    with patch.object(main, "BACKUP_ENCRYPTION_KEY", ""), patch.object(auth, "verify_credentials", return_value=True):
        response = client.post(ROUTE, json={"password": "pw"}, headers=headers)
        assert response.status_code == 400
        assert client.get(f"{ROUTE}/status").json()["key_configured"] is False


def test_other_user_cannot_download_and_unknown_job_is_404(env):
    _, manager, key = env
    job = manager.prepare("admin", False)
    manager.run(job, key)
    other = TestClient(main.app)
    assert other.get(f"{ROUTE}/{job.id}/download").status_code == 401
    assert manager.get(job.id, "someone-else") is None
    assert manager.claim_download(job.id, "someone-else") is None
    client, _ = _client()
    assert client.get(f"{ROUTE}/does-not-exist/download").status_code == 404


def test_only_one_running_job_and_expiry_removes_file(env):
    _, manager, key = env
    first = manager.prepare("admin", False)
    with pytest.raises(main.BackupBusyError):
        manager.prepare("admin", False)
    manager.run(first, key)
    assert first.path.is_file()
    second = manager.prepare("admin", False)  # 新備份會清掉先前未下載的檔案
    assert not first.path.exists()
    manager.run(second, key)
    second.finished_at -= 3600
    assert manager.expire() == 1
    assert not second.path.exists()


def test_work_dir_must_be_outside_storage(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    manager = BackupJobManager(
        storage / "work", storage, ttl_seconds=60, free_space_margin=0,
        filename_prefix="p", extension=".pbbak",
    )
    with pytest.raises(ValueError, match="storage"):
        manager.prepare("admin", False)


def test_failed_backup_reports_error_and_cleans_up(env):
    _, manager, key = env
    job = manager.prepare("admin", False)
    with patch("app.backup_jobs.shutil.disk_usage") as usage:
        usage.return_value.free = 0
        manager.run(job, key)
    assert job.state == "failed"
    assert "磁碟空間不足" in job.error
    assert not job.path.parent.exists()


def test_invalid_key_blocks_production_startup():
    with patch.object(main, "PRODUCTION_MODE", True), \
         patch.object(main, "SECURE_COOKIES", True), \
         patch.object(main, "PUBLIC_BASE_URL", "https://photo.example.com"), \
         patch.object(main, "BACKUP_ENCRYPTION_KEY", "short"):
        with pytest.raises(RuntimeError, match="備份金鑰"):
            main._validate_production_config()
