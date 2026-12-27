import io
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import app_state, auth, config, main, site_settings
from app.backup_crypto import BackupKeyError, decrypt_stream
from app.backup_jobs import BackupBusyError, BackupJobManager
from app.backup_keys import parse_key_file
from mfa_helpers import operator_session, send_codes

ROUTE = config.API_ADMIN_BACKUP_ROUTE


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
    auth._sessions.clear()
    with patch.object(app_state, "backup_jobs", manager):
        yield tmp_path, manager
    auth._sessions.clear()


def _client(username="admin"):
    client = TestClient(main.app)
    client.cookies.set(config.SESSION_COOKIE_NAME, operator_session(username))
    csrf = client.get("/api/auth/csrf").json()["token"]
    return send_codes(client) if username == "admin" else client, {"X-CSRF-Token": csrf}


def _key(client, headers, job_id):
    """匯出金鑰每次都要再次驗證。"""
    with patch.object(auth, "verify_credentials", return_value=True):
        return client.post(f"{ROUTE}/{job_id}/key", json={"password": "pw"}, headers=headers)


def _authorize_download(client, headers, job_id):
    with patch.object(auth, "verify_credentials", return_value=True):
        response = client.post(f"{ROUTE}/{job_id}/download", json={"password": "pw"}, headers=headers)
    assert response.status_code == 200, response.text


def _download(client, headers, job_id):
    """每次下載都要先再次驗證。"""
    _authorize_download(client, headers, job_id)
    return client.get(f"{ROUTE}/{job_id}/download")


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


def test_super_admin_can_download_again_until_expiry(env):
    tmp_path, manager = env
    client, headers = _client()
    status = client.get(f"{ROUTE}/status").json()
    assert status["job"] is None

    with patch.object(auth, "verify_credentials", return_value=True):
        response = client.post(ROUTE, json={"password": "pw"}, headers=headers)
    assert response.status_code == 200
    job = _wait_ready(client, response.json()["job"]["id"])
    assert job["state"] == "ready"
    assert job["filename"].endswith("-no-credentials.pbbak")
    assert job["key_filename"] == job["filename"].replace(".pbbak", ".pbkey")
    assert "key" not in job

    key_response = _key(client, headers, job["id"])
    assert key_response.status_code == 200
    assert job["key_filename"] in key_response.headers["content-disposition"]
    assert key_response.headers["cache-control"] == "no-store"
    key, _ = parse_key_file(key_response.content)

    download = _download(client, headers, job["id"])
    assert download.status_code == 200
    assert "attachment" in download.headers["content-disposition"]
    assert download.headers["cache-control"] == "no-store"
    names = _plain_names(download.content, key)
    assert "incoming/a.jpg" in names
    assert "accounts.json" not in names and "line_config.json" not in names
    # 期限內可以再次下載同一份檔案與同一把金鑰，逾時後一起清除
    assert _download(client, headers, job["id"]).content == download.content
    assert parse_key_file(_key(client, headers, job["id"]).content)[0] == key
    assert client.get(f"{ROUTE}/{job['id']}").json()["job"]["backup_downloaded"] is True
    manager.get(job["id"], "admin").expires_at -= 3600
    assert _key(client, headers, job["id"]).status_code == 404
    assert client.get(f"{ROUTE}/{job['id']}/download").status_code == 404
    assert not any((tmp_path / "work").rglob("*.pbbak"))


def test_each_backup_gets_its_own_key(env):
    _, manager = env
    client, headers = _client()
    blobs = []
    for _ in range(2):
        with patch.object(auth, "verify_credentials", return_value=True):
            job_id = client.post(ROUTE, json={"password": "pw"}, headers=headers).json()["job"]["id"]
        _wait_ready(client, job_id)
        key, _ = parse_key_file(_key(client, headers, job_id).content)
        blobs.append((key, _download(client, headers, job_id).content))
    (key_a, blob_a), (key_b, blob_b) = blobs
    assert key_a != key_b
    assert "incoming/a.jpg" in _plain_names(blob_b, key_b)
    with pytest.raises(BackupKeyError, match="不是同一組"):
        _plain_names(blob_a, key_b)


def test_include_sensitive_option(env):
    client, headers = _client()
    with patch.object(auth, "verify_credentials", return_value=True):
        job_id = client.post(ROUTE, json={"password": "pw", "include_sensitive": True}, headers=headers).json()["job"]["id"]
    job = _wait_ready(client, job_id)
    assert job["filename"].endswith("-full.pbbak")
    key, _ = parse_key_file(_key(client, headers, job_id).content)
    names = _plain_names(_download(client, headers, job_id).content, key)
    assert {"accounts.json", "line_config.json"} <= names


def test_requires_password_super_admin_and_csrf(env):
    client, headers = _client()
    assert client.post(ROUTE, json={"password": "pw"}).status_code == 403  # 缺 CSRF
    with patch.object(auth, "verify_credentials", return_value=False):
        response = client.post(ROUTE, json={"password": "wrong"}, headers=headers)
    assert response.status_code == 403 and response.json()["detail"] == "密碼錯誤"

    staff, staff_headers = _client("staff")
    with patch.object(auth, "verify_credentials", return_value=True):
        assert staff.post(ROUTE, json={"password": "pw"}, headers=staff_headers).status_code == 403
    assert staff.get(f"{ROUTE}/status").status_code == 403


def test_other_user_cannot_download_and_unknown_job_is_404(env):
    _, manager = env
    job = manager.prepare("admin", False)
    manager.run(job)
    other = TestClient(main.app)
    assert other.get(f"{ROUTE}/{job.id}/download").status_code == 401
    csrf = {"X-CSRF-Token": other.get("/api/auth/csrf").json()["token"]}
    assert other.post(f"{ROUTE}/{job.id}/key", json={"password": "pw"}, headers=csrf).status_code == 401
    assert manager.key_for(job.id, "someone-else") is None
    assert manager.get(job.id, "someone-else") is None
    assert manager.ready_for(job.id, "someone-else") is None
    client, headers = _client()
    assert client.get(f"{ROUTE}/does-not-exist/download").status_code == 404
    assert _key(client, headers, "does-not-exist").status_code == 404


def test_only_one_running_job_and_expiry_removes_file(env):
    _, manager = env
    first = manager.prepare("admin", False)
    with pytest.raises(BackupBusyError):
        manager.prepare("admin", False)
    manager.run(first)
    assert first.path.is_file()
    second = manager.prepare("admin", False)  # 新備份會清掉先前未下載的檔案
    assert not first.path.exists()
    manager.run(second)
    second.expires_at -= 3600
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
    _, manager = env
    job = manager.prepare("admin", False)
    with patch("app.backup_jobs.shutil.disk_usage") as usage:
        usage.return_value.free = 0
        manager.run(job)
    assert job.state == "failed"
    assert "磁碟空間不足" in job.error
    assert not job.path.parent.exists()


def test_cancel_endpoint_stops_running_backup(env):
    tmp_path, manager = env
    client, headers = _client()
    job = manager.prepare("admin", False)
    assert client.delete(f"{ROUTE}/{job.id}", headers=headers).status_code == 200
    assert job.state == "cancelled" and job.key == b""
    assert not manager.is_running()
    assert client.delete(f"{ROUTE}/{job.id}", headers=headers).status_code == 404
    # 背景執行緒在下一個讀取區塊停止，不留下檔案
    manager.run(job)
    assert job.state == "cancelled"
    assert not job.path.parent.exists()
    assert _key(client, headers, job.id).status_code == 404


def test_cancel_requires_super_admin(env):
    _, manager = env
    job = manager.prepare("admin", False)
    client, headers = _client("staff")
    assert client.delete(f"{ROUTE}/{job.id}", headers=headers).status_code == 403
    assert job.state == "running"


def test_storage_changes_during_backup_warn_then_cancel(env):
    _, manager = env
    client, headers = _client()
    job = manager.prepare("admin", False)
    body = {"main_title": "a", "subtitle": "b", "middle_text": "c", "font": "Noto Sans JP"}
    with patch.object(site_settings, "save_index_text") as save:
        response = client.post("/api/admin/index-text", json=body, headers=headers)
        assert response.status_code == 409
        assert response.json()["backup_running"] is True
        assert job.state == "running" and not save.called
        response = client.post(
            "/api/admin/index-text", json=body,
            headers={**headers, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"},
        )
        assert response.status_code == 200
        assert save.called
    assert job.state == "cancelled"


def test_backup_guard_ignores_exempt_and_unauthenticated_requests(env):
    _, manager = env
    job = manager.prepare("admin", False)
    anonymous = TestClient(main.app)
    csrf = anonymous.get("/api/auth/csrf").json()["token"]
    response = anonymous.post(
        "/api/admin/reset", headers={"X-CSRF-Token": csrf, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"},
    )
    assert response.status_code == 401
    assert job.state == "running"
    client, headers = _client()
    # 備份自己的端點不受影響（查詢、下載金鑰等）
    assert client.get(f"{ROUTE}/{job.id}").status_code == 200
    assert job.state == "running"


def _ready_job(manager):
    job = manager.prepare("admin", False)
    manager.run(job)
    assert job.state == "ready"
    return job


def test_interrupted_download_keeps_backup_and_restarts_deadline(env):
    _, manager = env
    job = _ready_job(manager)
    manager.begin_download(job)
    job.expires_at = time.time() - 1
    assert manager.expire() == 0  # 下載途中不會因為逾時被清除
    manager.end_download(job)  # 完成或中斷都會呼叫
    assert job.expires_at > time.time()
    client, headers = _client()
    assert _download(client, headers, job.id).status_code == 200
    assert job.downloads == 0


def test_finished_backup_can_be_deleted(env):
    _, manager = env
    job = _ready_job(manager)
    staff, staff_headers = _client("staff")
    assert staff.delete(f"{ROUTE}/{job.id}", headers=staff_headers).status_code == 403
    client, headers = _client()
    with patch.object(auth, "verify_credentials", return_value=True):
        deleted = client.request("DELETE", f"{ROUTE}/{job.id}", json={"password": "pw"}, headers=headers)
    assert deleted.json() == {"job": None}
    assert not job.path.parent.exists() and job.key == b""
    assert client.get(f"{ROUTE}/{job.id}/download").status_code == 404
    assert _key(client, headers, job.id).status_code == 404
    assert client.delete(f"{ROUTE}/{job.id}", headers=headers).status_code == 404


def test_rejected_change_does_not_stop_backup(env):
    _, manager = env
    client, headers = _client()
    job = manager.prepare("admin", False)
    confirmed = {**headers, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"}
    assert client.post("/api/admin/index-text", json={"main_title": 1}, headers=confirmed).status_code == 422
    with patch.object(auth, "verify_credentials", return_value=False):
        assert client.post("/api/admin/reset", json={"password": "x"}, headers=confirmed).status_code == 403
        cleared = client.request("DELETE", "/api/admin/incoming", json={"password": "x"}, headers=confirmed)
        assert cleared.status_code == 403
    assert job.state == "running"


def test_reset_stops_only_the_backup_that_was_confirmed(env):
    """確認停止的是第一份；驗證密碼期間換成另一份，沒有人確認過要停止它。"""
    _, manager = env
    client, headers = _client()
    first, later = manager.prepare("admin", False), []

    def replaced(*_args):
        manager.cancel_running(first.id)
        later.append(manager.prepare("admin", False))
        return True

    with patch.object(auth, "verify_credentials", side_effect=replaced):
        refused = client.post("/api/admin/reset", json={"password": "pw"},
                              headers={**headers, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"})
    assert refused.status_code == 409 and later[0].state == "running" and not app_state.reset_active


def test_backup_finishing_during_a_change_is_discarded(env):
    _, manager = env
    client, headers = _client()
    job = manager.prepare("admin", False)
    body = {"main_title": "a", "subtitle": "b", "middle_text": "c", "font": "Noto Sans JP"}
    with patch.object(site_settings, "save_index_text", side_effect=lambda *a, **k: manager.run(job)):
        client.post("/api/admin/index-text", json=body, headers={**headers, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"})
    assert job.state == "cancelled" and job.key == b""
    assert not job.path.parent.exists()


def test_other_accounts_cannot_stop_backup(env):
    _, manager = env
    job = manager.prepare("admin", False)
    client, headers = _client("staff")
    body = {"main_title": "a", "subtitle": "b", "middle_text": "c", "font": "Noto Sans JP"}
    for extra in ({}, {config.BACKUP_CANCEL_CONFIRM_HEADER: "1"}):
        response = client.post("/api/admin/index-text", json=body, headers={**headers, **extra})
        assert response.status_code == 409
        assert "管理員正在建立備份" in response.json()["detail"]
        assert "backup_running" not in response.json()
    assert job.state == "running"


def test_backup_and_reset_wait_for_other_storage_operations(env):
    _, manager = env
    client, headers = _client()
    with patch.object(auth, "verify_credentials", return_value=True):
        with patch.object(app_state, "reset_active", True):
            for route in (ROUTE, "/api/admin/reset"):
                response = client.post(route, json={"password": "pw"}, headers=headers)
                assert response.status_code == 409 and "重置" in response.json()["detail"]
        with patch.object(app_state.restore_jobs, "is_busy", return_value=True):
            for route in (ROUTE, "/api/admin/reset"):
                response = client.post(route, json={"password": "pw"}, headers=headers)
                assert response.status_code == 409 and "還原" in response.json()["detail"]
    assert manager.latest_for("admin") is None
    assert app_state.reset_active is False
