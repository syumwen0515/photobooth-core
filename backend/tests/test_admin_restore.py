import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import app_state, auth, backup, config, lifecycle, main, restore_flow, tunnels
from app.backup import create_backup
from app.backup_crypto import new_backup_key
from app.backup_jobs import BackupJobManager
from app.backup_keys import build_key_file
from app.restore_jobs import RestoreManager
from mfa_helpers import operator_session, send_codes

ROUTE = config.API_ADMIN_RESTORE_ROUTE
UPLOAD = config.API_ADMIN_RESTORE_UPLOAD_ROUTE
STATUS = config.API_ADMIN_RESTORE_STATUS_ROUTE


@pytest.fixture
def env(tmp_path):
    storage = tmp_path / "storage"
    (storage / "incoming").mkdir(parents=True)
    (storage / "incoming" / "a.jpg").write_bytes(b"jpeg")
    global _key_content
    key = new_backup_key()
    _key_content = build_key_file(key).decode()
    backup_file = create_backup(tmp_path / "b.pbbak", storage, encryption_key=key, include_sensitive=False)
    restore_manager = RestoreManager(tmp_path / "work", ttl_seconds=60)
    backup_manager = BackupJobManager(
        tmp_path / "work", storage, ttl_seconds=60, free_space_margin=0,
        filename_prefix="p", extension=".pbbak",
    )
    calls = {"restore": [], "reload": 0, "watcher": 0, "accounts_thread": []}

    def fake_restore(path, storage_dir, *, encryption_key, require_encrypted, end_event_mode, notices):
        assert end_event_mode is tunnels.prepare_restore
        calls["restore"].append((Path(path).read_bytes()[:8], require_encrypted, encryption_key == key))
        return tmp_path / ".storage-pre-restore-20261208-000000-abcd1234"

    def fake_reload():
        calls["reload"] += 1
        auth._sessions.clear()
        return []

    auth._sessions.clear()
    with patch.object(app_state, "restore_jobs", restore_manager), \
         patch.object(app_state, "backup_jobs", backup_manager), \
         patch.object(backup, "restore_backup", fake_restore), \
         patch.object(restore_flow, "_reload_state_after_restore", fake_reload), \
         patch.object(auth, "init", lambda path: calls["accounts_thread"].append(threading.current_thread())), \
         patch.object(lifecycle, "start_incoming_watcher", lambda loop: calls.__setitem__("watcher", calls["watcher"] + 1)):
        yield backup_file, restore_manager, calls
    auth._sessions.clear()
    app_state.maintenance_active = False


@asynccontextmanager
async def _no_lifespan(app):
    yield


@pytest.fixture(autouse=True)
def persistent_loop():
    """還原在背景 task 執行，需要跨請求存活的事件迴圈（不啟動 Watchdog 等 lifespan 工作）。"""
    global _shared
    with patch.object(main.app.router, "lifespan_context", _no_lifespan):
        _shared = TestClient(main.app)
        with _shared:
            yield
    _shared = None


_shared = None


def _client(username="admin"):
    client = _shared  # 共用同一個事件迴圈；切換帳號時清除 cookie
    client.cookies.clear()
    client.cookies.set(config.SESSION_COOKIE_NAME, operator_session(username))
    csrf = client.get("/api/auth/csrf").json()["token"]
    if username == "admin" and "request" not in vars(client):
        send_codes(client)
    return client, {"X-CSRF-Token": csrf}


def _upload(client, headers, data, name="b.pbbak"):
    return client.post(UPLOAD, content=data, headers={
        **headers, "Content-Type": "application/octet-stream", "X-Backup-Filename": name,
    })


_key_content = ""


def _send_key(client, headers, pending_id, content=None):
    return client.post(f"{ROUTE}/{pending_id}/key", json={"content": content or _key_content}, headers=headers)


def _upload_and_key(client, headers, data, content=None):
    response = _upload(client, headers, data)
    assert response.status_code == 200, response.text
    pending = response.json()["pending"]
    assert pending["state"] == "awaiting_key"
    assert _send_key(client, headers, pending["id"], content).status_code == 200
    return pending


def _wait_pending(client, wanted):
    for _ in range(200):
        pending = client.get(STATUS).json()["pending"]
        if pending and pending["state"] in wanted:
            return pending
        time.sleep(0.02)
    raise AssertionError(f"pending never reached {wanted}")


def test_upload_verifies_and_restore_runs_in_maintenance_mode(env):
    backup_file, manager, calls = env
    client, headers = _client()
    _upload_and_key(client, headers, backup_file.read_bytes())
    pending = _wait_pending(client, {"verified"})
    assert pending["info"]["photo_count"] == 1
    assert pending["info"]["includes_sensitive"] is False

    with patch.object(auth, "verify_credentials", return_value=False):
        assert client.post(f"{ROUTE}/{pending['id']}/confirm", json={"password": "x"}, headers=headers).status_code == 403
    assert calls["restore"] == []

    with patch.object(auth, "verify_credentials", return_value=True):
        response = client.post(f"{ROUTE}/{pending['id']}/confirm", json={"password": "pw"}, headers=headers)
    assert response.status_code == 200
    for _ in range(200):
        if manager.last_result:
            break
        time.sleep(0.02)
    result = manager.last_result
    assert result["state"] == "done", result
    assert result["previous"] == ".storage-pre-restore-20261208-000000-abcd1234"
    assert calls["restore"] == [(b"PBBAKENC", True, True)]
    assert calls["reload"] == 1 and calls["watcher"] == 1
    loop_thread = _shared.portal.call(threading.current_thread)
    assert len(calls["accounts_thread"]) == 1 and loop_thread not in calls["accounts_thread"]  # 會等待帳號鎖
    assert app_state.maintenance_active is False
    # 所有 session 失效，需要重新登入
    assert client.get(STATUS).status_code == 401
    assert not any((manager.upload_dir).glob("*.pbbak"))


def test_tampered_upload_is_rejected_before_confirm(env):
    backup_file, manager, calls = env
    client, headers = _client()
    data = bytearray(backup_file.read_bytes())
    data[len(data) // 2] ^= 0x40
    _upload_and_key(client, headers, bytes(data))
    pending = _wait_pending(client, {"invalid"})
    assert "驗證失敗" in pending["error"] or "修改" in pending["error"]
    with patch.object(auth, "verify_credentials", return_value=True):
        assert client.post(f"{ROUTE}/{pending['id']}/confirm", json={"password": "pw"}, headers=headers).status_code == 404
    assert calls["restore"] == []
    assert not any(manager.upload_dir.glob("*.pbbak"))


def test_plain_zip_upload_is_rejected(env, tmp_path):
    backup_file, manager, calls = env
    client, headers = _client()
    plain = create_backup(tmp_path / "plain.zip", tmp_path / "storage")
    _upload_and_key(client, headers, plain.read_bytes())
    pending = _wait_pending(client, {"invalid"})
    assert "加密備份" in pending["error"]


def test_restore_routes_require_super_admin_and_csrf(env):
    backup_file, _, _ = env
    staff, staff_headers = _client("staff")
    assert staff.get(STATUS).status_code == 403
    assert _upload(staff, staff_headers, b"x").status_code == 403
    assert _send_key(staff, staff_headers, "x").status_code == 403
    admin, _ = _client()
    assert admin.post(UPLOAD, content=b"x").status_code == 403  # 缺 CSRF
    assert admin.post(f"{ROUTE}/x/key", json={"content": _key_content}).status_code == 403


def test_upload_size_limit(env):
    client, headers = _client()
    with patch.object(config, "BACKUP_RESTORE_MAX_UPLOAD_BYTES", 10):
        response = _upload(client, headers, b"PBBAKENC" + b"\0" * 100)
    assert response.status_code == 413
    pending = client.get(STATUS).json()["pending"]
    assert pending is None or pending["state"] == "invalid"


def test_cancel_removes_pending_upload(env):
    backup_file, manager, _ = env
    client, headers = _client()
    _upload_and_key(client, headers, backup_file.read_bytes())
    _wait_pending(client, {"verified"})
    assert client.delete(UPLOAD, headers=headers).json() == {"removed": True}
    assert client.get(STATUS).json()["pending"] is None
    assert not any(manager.upload_dir.glob("*.pbbak"))


def test_maintenance_gate_blocks_requests_but_allows_status(env):
    client, _ = _client()
    app_state.maintenance_active = True
    try:
        response = client.get("/api/gallery")
        assert response.status_code == 503
        assert response.headers["retry-after"]
        assert client.get("/health/live").status_code == 200
        page = client.get("/login")
        assert page.status_code == 503 and "text/html" in page.headers["content-type"]
        assert client.get(STATUS).json()["maintenance"] is True
    finally:
        app_state.maintenance_active = False


def test_failed_restore_keeps_sessions_and_reports_error(env):
    backup_file, manager, calls = env
    client, headers = _client()
    _upload_and_key(client, headers, backup_file.read_bytes())
    pending = _wait_pending(client, {"verified"})

    def broken_restore(*args, **kwargs):
        raise ValueError("磁碟空間不足，無法安全還原")

    with patch.object(backup, "restore_backup", broken_restore), \
         patch.object(auth, "verify_credentials", return_value=True):
        client.post(f"{ROUTE}/{pending['id']}/confirm", json={"password": "pw"}, headers=headers)
        for _ in range(200):
            if manager.last_result:
                break
            time.sleep(0.02)
    assert manager.last_result["state"] == "failed"
    assert "磁碟空間不足" in manager.last_result["error"]
    assert calls["reload"] == 0 and calls["watcher"] == 1
    assert client.get(STATUS).status_code == 200


def test_wrong_key_keeps_upload_and_allows_retry(env):
    backup_file, manager, calls = env
    client, headers = _client()
    other_key = build_key_file(new_backup_key()).decode()
    pending = _upload_and_key(client, headers, backup_file.read_bytes(), other_key)
    pending = _wait_pending(client, {"awaiting_key"})
    assert "不是同一組" in pending["error"]
    assert any(manager.upload_dir.glob("*.pbbak"))
    with patch.object(auth, "verify_credentials", return_value=True):
        assert client.post(f"{ROUTE}/{pending['id']}/confirm", json={"password": "pw"}, headers=headers).status_code == 404
    # 格式錯誤的金鑰檔直接拒絕，狀態不變
    assert _send_key(client, headers, pending["id"], "garbage").status_code == 400
    assert _send_key(client, headers, pending["id"]).status_code == 200
    pending = _wait_pending(client, {"verified"})
    assert pending["error"] is None
    assert calls["restore"] == []


def test_key_is_required_before_verify(env):
    backup_file, manager, _ = env
    client, headers = _client()
    pending = _upload(client, headers, backup_file.read_bytes()).json()["pending"]
    assert pending["state"] == "awaiting_key" and pending["info"] is None
    with patch.object(auth, "verify_credentials", return_value=True):
        assert client.post(f"{ROUTE}/{pending['id']}/confirm", json={"password": "pw"}, headers=headers).status_code == 404
    assert _send_key(client, headers, "unknown-id").status_code == 404
    assert "key" not in client.get(STATUS).json()["pending"]


def test_key_must_arrive_within_upload_window(env):
    backup_file, manager, _ = env
    client, headers = _client()
    pending = _upload(client, headers, backup_file.read_bytes()).json()["pending"]
    assert pending["deadline"] > pending["created_at"]
    manager._pending.deadline = time.time() - 1
    response = _send_key(client, headers, pending["id"])
    assert response.status_code == 404
    assert "時限" in response.json()["detail"]
    assert not any(manager.upload_dir.glob("*.pbbak"))
    status = client.get(STATUS).json()
    assert status["pending"] is None
    assert status["last_expired"]["filename"] == "b.pbbak"


def test_background_expiry_removes_awaiting_upload(env):
    backup_file, manager, _ = env
    client, headers = _client()
    _upload(client, headers, backup_file.read_bytes())
    assert any(manager.upload_dir.glob("*.pbbak"))
    manager._pending.deadline = time.time() - 1
    assert manager.expire() is True  # 背景清除工作呼叫的同一個方法，不需開啟後台
    assert not any(manager.upload_dir.glob("*.pbbak"))


def test_upload_exceeding_window_is_aborted(env):
    backup_file, manager, _ = env
    client, headers = _client()
    manager.window_seconds = -1
    response = _upload(client, headers, backup_file.read_bytes())
    assert response.status_code == 408
    assert not any(manager.upload_dir.glob("*.pbbak"))


def test_restore_upload_during_backup_warns_then_cancels_backup(env):
    backup_file, _, _ = env
    client, headers = _client()
    job = app_state.backup_jobs.prepare("admin", False)
    response = _upload(client, headers, backup_file.read_bytes())
    assert response.status_code == 409 and response.json()["backup_running"] is True
    assert job.state == "running"
    response = _upload(client, {**headers, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"}, backup_file.read_bytes())
    assert response.status_code == 200
    assert job.state == "cancelled"


def test_upload_is_refused_up_front_when_restore_cannot_swap_storage(env):
    backup_file, manager, calls = env
    client, headers = _client()
    with patch.object(backup, "restore_location_problem", lambda storage_dir: "服務帳號無法寫入 storage 的上一層目錄"):
        response = _upload(client, headers, backup_file.read_bytes())
    assert response.status_code == 409
    assert "上一層目錄" in response.json()["detail"]
    assert client.get(STATUS).json()["pending"] is None


def _verified(client, headers, backup_file):
    _upload_and_key(client, headers, backup_file.read_bytes())
    return _wait_pending(client, {"verified"})


def _confirm(client, headers, pending):
    with patch.object(auth, "verify_credentials", return_value=True):
        return client.post(f"{ROUTE}/{pending['id']}/confirm", json={"password": "pw"}, headers=headers)


def test_waiting_for_key_only_follows_the_shown_deadline(env):
    backup_file, manager, _ = env
    client, headers = _client()
    _upload(client, headers, backup_file.read_bytes())
    manager._pending.finished_at = time.time() - 10 * manager.ttl_seconds  # 早就超過「等待確認」的時限
    assert manager.expire() is False
    manager._pending.deadline = time.time() - 1
    assert manager.expire() is True
    assert client.get(STATUS).json()["last_expired"]["reason"] == "key"


def test_unconfirmed_restore_expires_with_reason_until_next_upload(env):
    backup_file, manager, _ = env
    client, headers = _client()
    pending = _verified(client, headers, backup_file)
    assert time.time() < pending["deadline"] <= time.time() + manager.ttl_seconds
    manager._pending.deadline = time.time() - 1
    expired = client.get(STATUS).json()["last_expired"]
    assert (expired["filename"], expired["reason"]) == ("b.pbbak", "confirm")
    _upload(client, headers, backup_file.read_bytes())
    assert client.get(STATUS).json()["last_expired"] is None


def test_not_enough_space_is_reported_before_maintenance(env):
    backup_file, manager, calls = env
    client, headers = _client()
    pending = _verified(client, headers, backup_file)
    space = client.get(STATUS).json()["space"]
    assert space["problem"] is None and space["required_bytes"] > 0 and space["free_bytes"] > 0
    with patch.object(backup.shutil, "disk_usage") as usage:
        usage.return_value.free = 1024
        assert "目前剩下 1.0 KB" in client.get(STATUS).json()["space"]["problem"]
        response = _confirm(client, headers, pending)
    assert response.status_code == 409 and "磁碟空間不足" in response.json()["detail"]
    assert calls["restore"] == [] and app_state.maintenance_active is False
    assert client.get(STATUS).json()["pending"]["state"] == "verified"  # 清出空間後可以再試


def test_upload_reports_space_needed_for_the_whole_restore(env):
    backup_file, manager, _ = env
    client, headers = _client()
    data = backup_file.read_bytes()
    with patch.object(backup.shutil, "disk_usage") as usage, \
         patch.object(config, "BACKUP_FREE_SPACE_MARGIN_BYTES", 0):
        usage.return_value.free = len(data) * 2 - 1
        response = _upload(client, headers, data)
    assert response.status_code == 400
    assert "磁碟空間不足" in response.json()["detail"] and "目前剩下" in response.json()["detail"]


def test_restore_is_cancelled_when_an_operation_does_not_finish(env):
    backup_file, manager, calls = env
    client, headers = _client()
    pending = _verified(client, headers, backup_file)
    with patch.object(config, "BACKUP_RESTORE_DRAIN_SECONDS", 0.2), \
         patch.object(restore_flow.app_state, "inflight_requests", 5):
        assert _confirm(client, headers, pending).status_code == 200
        for _ in range(200):
            if manager.last_result:
                break
            time.sleep(0.02)
    assert manager.last_result["state"] == "failed" and "操作沒有完成" in manager.last_result["error"]
    assert calls["restore"] == [] and calls["watcher"] == 0
    assert app_state.maintenance_active is False
    # 不必重新上傳，直接再確認一次就能還原
    manager.last_result = None
    assert client.get(STATUS).json()["pending"]["state"] == "verified"
    assert _confirm(client, headers, pending).status_code == 200
    for _ in range(200):
        if manager.last_result:
            break
        time.sleep(0.02)
    assert manager.last_result["state"] == "done"


def test_restore_stops_only_the_backup_that_was_confirmed(env):
    backup_file, _, _ = env
    client, headers = _client()
    pending = _verified(client, headers, backup_file)
    first, later = app_state.backup_jobs.prepare("admin", False), []

    def replaced(*_args):
        app_state.backup_jobs.cancel_running(first.id)
        later.append(app_state.backup_jobs.prepare("admin", False))
        return True

    with patch.object(auth, "verify_credentials", side_effect=replaced):
        refused = client.post(f"{config.API_ADMIN_RESTORE_ROUTE}/{pending['id']}/confirm", json={"password": "pw"},
                              headers={**headers, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"})
    assert refused.status_code == 409 and later[0].state == "running"
    assert app_state.restore_jobs.pending_for("admin").state == "verified"


def test_restore_waits_for_reset_and_invalid_request_keeps_backup(env):
    backup_file, _, _ = env
    client, headers = _client()
    pending = _verified(client, headers, backup_file)
    with patch.object(app_state, "reset_active", True):
        assert _confirm(client, headers, pending).status_code == 409
        assert _upload(client, headers, backup_file.read_bytes()).status_code == 409
    job = app_state.backup_jobs.prepare("admin", False)
    confirmed = {**headers, config.BACKUP_CANCEL_CONFIRM_HEADER: "1"}
    assert _confirm(client, confirmed, {"id": "unknown"}).status_code == 404
    assert _send_key(client, confirmed, "unknown").status_code == 404
    assert job.state == "running"
