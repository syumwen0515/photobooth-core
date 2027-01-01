"""影響大的後台操作：啟動對外連線、大量刪除照片、開啟公開相簿，以及備份的下載與刪除。

每次驗證與範圍授權的共同規則在 test_step_up.py；這裡檢查各操作自己的權限、依實際狀態的判斷，
以及執行途中登出、過期或狀態改變。競爭條件以 Gate（Event）與 Barrier 指定誰先執行。
"""
import ast
import asyncio
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module

import pytest

from app import (
    account_lock, app_state, auth, config, main, mfa_tickets, ngrok_manager, photo_library, route_security, site_settings,
    step_up, thumbnails, tunnels,
)
from app.backup_jobs import BackupJobManager
from mfa_helpers import fresh_totp, grant, post
from race_helpers import WAIT, Gate, interrupt
from test_mfa_login import ADMIN, STAFF, _sign_in, accounts, admin, staff  # noqa: F401
from test_mfa_races import _log_out, _same_browser, _send, writes  # noqa: F401
from test_step_up import ACCOUNTS, CONNECTIONS, EVERY_TIME, RUNNABLE, _at, _proof, _reason, _run, world  # noqa: F401
from test_tunnels import fake, state_file  # noqa: F401

DELETE_PHOTOS, CLEAR = "/api/admin/incoming/delete", "/api/admin/incoming"
GALLERY = "/api/admin/gallery-settings"
START = {"ngrok": "/api/admin/ngrok/start", "cloudflare": "/api/admin/cloudflare/start"}


def _staff_proof(client):
    return {"password": STAFF, "code": fresh_totp("staff", client.secret)}


# ── 啟動對外連線 ──

@pytest.fixture
def tunnel(admin, fake):  # noqa: F811
    """真正的 tunnels.py，只有 ngrok 與 cloudflared 程序是假的。"""
    return fake


def _start(client, provider="ngrok"):
    return post(client, START[provider], port=8000)


@pytest.mark.parametrize("provider", list(START))
def test_only_admin_starts_a_tunnel_and_anyone_signed_in_stops_it(admin, staff, tunnel, provider):  # noqa: F811
    grant(staff.cookies["pb_session"])  # 有授權紀錄也一樣
    refused = post(staff, START[provider], port=8000, **_staff_proof(staff))
    assert refused.status_code == 403 and "僅 admin 可啟動" in refused.json()["detail"]
    assert _reason(_start(admin, provider)) == (403, "step_up_required")
    grant(admin.cookies["pb_session"], ACCOUNTS)  # 另一個範圍的授權不算
    assert _reason(_start(admin, provider)) == (403, "step_up_required")
    assert not tunnel.starts and not state_file().exists()
    grant(admin.cookies["pb_session"], CONNECTIONS)
    assert _start(admin, provider).status_code == 200 and tunnel.running[provider]
    assert post(staff, START[provider].replace("start", "stop")).status_code == 200  # 停止維持任何帳號都可以
    assert not tunnel.running[provider]


def test_starting_and_stopping_are_audited_including_refusals(admin, staff, tunnel, monkeypatch):  # noqa: F811
    entries = []
    monkeypatch.setattr(app_state.audit_log, "record", lambda **entry: entries.append(entry))
    grant(admin.cookies["pb_session"])
    _start(admin)
    post(staff, "/api/admin/ngrok/stop")
    _start(staff)
    assert [(entry["actor"], entry["action"], entry["status"], entry["ip"]) for entry in entries] == [
        ("admin", "啟動 ngrok", 200, "198.51.100.7"), ("staff", "停止 ngrok", 200, "198.51.100.7"),
        ("staff", "啟動 ngrok", 403, "198.51.100.7"),
    ]


def _end_scope(client):
    mfa_tickets.forget_session(client.cookies["pb_session"])


ENDINGS = {
    "logout": lambda client, patch: _log_out(client)(),
    "grant-replaced": lambda client, patch: _end_scope(client),
    "expired": lambda client, patch: _at(patch, 601),
    "password-changed": lambda client, patch: auth.change_password("admin", "changed-password-1"),
}


@pytest.mark.parametrize("ending", list(ENDINGS))
@pytest.mark.parametrize("provider", list(START))
def test_tunnel_that_loses_permission_while_starting_is_stopped(admin, tunnel, monkeypatch, provider, ending):  # noqa: F811
    """程序已經啟動、還沒記住之前授權消失：停掉，服務重開後也不會自動恢復。"""
    grant(admin.cookies["pb_session"])
    gate = Gate(monkeypatch, tunnels, "_launch")
    refused = interrupt(gate, lambda: _start(admin, provider), lambda: ENDINGS[ending](admin, monkeypatch))
    assert refused.status_code in (401, 403)
    assert tunnel.starts and not any(tunnel.running.values())
    assert not state_file().exists() and tunnels.status()["state"] == "stopped"


def test_tunnel_is_not_launched_when_permission_ended_before(admin, tunnel, monkeypatch):  # noqa: F811
    grant(admin.cookies["pb_session"])
    gate = Gate(monkeypatch, tunnels, "_begin")
    assert interrupt(gate, lambda: _start(admin), _log_out(admin)).status_code == 401
    assert not tunnel.starts


def test_refused_second_start_keeps_the_tunnel_that_was_already_running(admin, tunnel, monkeypatch):  # noqa: F811
    grant(admin.cookies["pb_session"])
    assert _start(admin).status_code == 200
    gate = Gate(monkeypatch, tunnels, "_launch")
    assert interrupt(gate, lambda: _start(admin), _log_out(admin)).status_code == 401
    assert tunnel.running["ngrok"] and tunnels.status()["state"] == "running"


# ── 大量刪除照片 ──

@pytest.fixture
def photos(admin, tmp_path, monkeypatch):  # noqa: F811
    folder = tmp_path / "incoming"
    folder.mkdir()
    monkeypatch.setattr(config, "INCOMING_DIR", folder)
    monkeypatch.setattr(photo_library, "_forget", lambda names: None)
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (folder / name).write_bytes(b"x")
    return folder


def _names(folder):
    return sorted(path.name for path in folder.iterdir())


def test_batch_delete_asks_again_every_time(admin, staff, photos):  # noqa: F811
    grant(admin.cookies["pb_session"])
    grant(staff.cookies["pb_session"])
    assert post(admin, DELETE_PHOTOS, filenames=["a.jpg"]).status_code == 422
    for client, password in ((admin, ADMIN), (staff, STAFF)):
        assert _reason(post(client, DELETE_PHOTOS, filenames=["a.jpg"], password=password)) == (403, "step_up_required")
    assert _names(photos) == ["a.jpg", "b.jpg", "c.jpg"]
    proof = _staff_proof(staff)
    assert post(staff, DELETE_PHOTOS, filenames=["a.jpg"], **proof).json()["deleted"] == ["a.jpg"]
    assert _reason(post(staff, DELETE_PHOTOS, filenames=["b.jpg"], **proof)) == (403, "used_code")
    assert _names(photos) == ["b.jpg", "c.jpg"]


def test_one_photo_is_still_deleted_without_asking(staff, photos):  # noqa: F811
    assert _send(staff, "DELETE", f"{CLEAR}/a.jpg").status_code == 200
    assert _names(photos) == ["b.jpg", "c.jpg"]


def test_only_admin_clears_all_photos(admin, staff, photos):  # noqa: F811
    grant(staff.cookies["pb_session"])
    refused = _send(staff, "DELETE", CLEAR, **_staff_proof(staff))
    assert refused.status_code == 403 and "僅 admin" in refused.json()["detail"]
    grant(admin.cookies["pb_session"])
    assert _reason(_send(admin, "DELETE", CLEAR, password=ADMIN)) == (403, "step_up_required")
    assert len(_names(photos)) == 3
    assert _send(admin, "DELETE", CLEAR, **_proof(admin)).json()["count"] == 3
    assert _names(photos) == []


@pytest.mark.parametrize("path, body", [(DELETE_PHOTOS, {"filenames": ["a.jpg", "b.jpg"]}), (CLEAR, {})])
def test_logout_before_the_photos_are_deleted_keeps_them(admin, photos, monkeypatch, path, body):  # noqa: F811
    proof = _proof(admin)
    gate = Gate(monkeypatch, account_lock, "acquire", 2)  # 第一次用掉驗證碼，第二次才是刪除
    method = "DELETE" if path == CLEAR else "POST"
    refused = interrupt(gate, lambda: _send(admin, method, path, **body, **proof), _log_out(admin))
    assert refused.status_code == 401 and len(_names(photos)) == 3


def test_photo_deleted_by_someone_else_meanwhile_is_skipped(admin, photos, monkeypatch):  # noqa: F811
    proof = _proof(admin)
    gate = Gate(monkeypatch, account_lock, "acquire", 2)
    done = interrupt(gate, lambda: post(admin, DELETE_PHOTOS, filenames=["a.jpg", "b.jpg"], **proof), (photos / "a.jpg").unlink)
    assert done.json() == {"deleted": ["b.jpg"], "errors": [], "count": 1}


# ── 公開相簿 ──

@pytest.fixture
def gallery(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GALLERY_CONFIG_FILE", tmp_path / "gallery_config.json")
    monkeypatch.setattr(site_settings, "gallery_config_cache", None)
    monkeypatch.setattr(thumbnails, "invalidate_public_thumbs", lambda: None)

    def state(**changes):
        if changes:
            site_settings.save_gallery_config({**site_settings.load_gallery_config(), **changes})
        return site_settings.load_gallery_config()
    return state


def _save_gallery(client, enabled, text="wm", **proof):
    return post(client, GALLERY, enabled=enabled, watermark_text=text, **proof)


def test_opening_the_gallery_is_for_admin_and_asks_every_time(admin, staff, gallery):  # noqa: F811
    for client in (admin, staff):
        grant(client.cookies["pb_session"])
    refused = _save_gallery(staff, True, **_staff_proof(staff))
    assert refused.status_code == 403 and "僅 admin 可開啟公開相簿" in refused.json()["detail"]
    assert _save_gallery(admin, True).status_code == 400
    assert _reason(_save_gallery(admin, True, password=ADMIN)) == (403, "step_up_required")
    assert gallery()["enabled"] is False
    proof = _proof(admin)
    assert _save_gallery(admin, True, **proof).status_code == 200 and gallery()["enabled"] is True
    assert _save_gallery(admin, False).status_code == 200 and gallery()["enabled"] is False  # 關閉不必驗證
    assert _reason(_save_gallery(admin, True, **proof)) == (403, "used_code")
    assert gallery()["enabled"] is False


def test_sub_account_closes_the_gallery_and_edits_the_watermark(staff, gallery):  # noqa: F811
    assert _save_gallery(staff, False, "closed").status_code == 200 and gallery()["watermark_text"] == "closed"
    gallery(enabled=True)
    assert _save_gallery(staff, True, "event").status_code == 200  # 已經開啟，只改浮水印：公開範圍沒有變
    assert gallery() == {"enabled": True, "watermark_text": "event"}
    assert _save_gallery(staff, False, "event").status_code == 200 and gallery()["enabled"] is False


def test_saving_the_watermark_cannot_reopen_a_gallery_closed_meanwhile(staff, gallery, monkeypatch):  # noqa: F811
    """檢查時是開啟的、寫入前被別人關閉：不能因為這次儲存又變成公開。"""
    gallery(enabled=True, watermark_text="old")
    gate = Gate(monkeypatch, account_lock, "acquire")
    refused = interrupt(gate, lambda: _save_gallery(staff, True, "new"), lambda: gallery(enabled=False))
    assert refused.status_code == 409
    assert gallery() == {"enabled": False, "watermark_text": "old"}


def test_unreadable_gallery_settings_count_as_closed(staff, gallery):  # noqa: F811
    config.GALLERY_CONFIG_FILE.write_text("broken", encoding="utf-8")
    assert _save_gallery(staff, True).status_code == 403


def test_photo_visibility_and_gallery_changes_are_audited(admin, photos, gallery, monkeypatch, tmp_path):  # noqa: F811
    entries = []
    monkeypatch.setattr(app_state.audit_log, "record", lambda **entry: entries.append(entry))
    monkeypatch.setattr(config, "GALLERY_HIDDEN_FILE", tmp_path / "hidden.json")
    monkeypatch.setattr(site_settings, "gallery_hidden_cache", None)
    assert _send(admin, "PUT", f"{CLEAR}/a.jpg/gallery", hidden=True).status_code == 200
    assert _save_gallery(admin, True, **_proof(admin)).status_code == 200
    assert post(admin, DELETE_PHOTOS, filenames=["a.jpg"], **_proof(admin)).status_code == 200
    assert [(entry["action"], entry["detail"]) for entry in entries] == [
        ("切換公開相簿顯示", {"filename": "a.jpg", "hidden": True}),
        ("修改公開相簿設定", {"method": "驗證碼", "enabled": True}),
        ("刪除選取的照片", {"method": "驗證碼", "count": 1}),
    ]


# ── 備份：下載 ──

@pytest.fixture
def backups(admin, tmp_path, monkeypatch):  # noqa: F811
    """真正的備份工作管理與檔案。"""
    storage = tmp_path / "storage"
    (storage / "incoming").mkdir(parents=True)
    (storage / "incoming" / "a.jpg").write_bytes(bytes(range(256)) * 2048)  # 比一次傳送的區塊大
    manager = BackupJobManager(
        tmp_path / "work", storage, ttl_seconds=600, free_space_margin=0, filename_prefix="b", extension=".pbbak")
    monkeypatch.setattr(app_state, "backup_jobs", manager)

    def ready(include_sensitive=False):
        job = manager.prepare("admin", include_sensitive)
        manager.run(job)
        assert job.state == "ready"
        return job
    manager.ready = ready
    return manager


def _url(job):
    return f"/api/admin/backup/{job.id}"


def _allow(client, job):
    response = post(client, f"{_url(job)}/download", **_proof(client))
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("include_sensitive", [False, True])
def test_every_backup_download_is_verified_and_used_once(admin, backups, include_sensitive):  # noqa: F811
    job = backups.ready(include_sensitive)
    grant(admin.cookies["pb_session"])
    assert _reason(admin.get(f"{_url(job)}/download")) == (403, "step_up_required")
    _allow(admin, job)
    assert admin.get(f"{_url(job)}/download").content == job.path.read_bytes()
    assert _reason(admin.get(f"{_url(job)}/download")) == (403, "step_up_required")


@pytest.mark.parametrize("headers", [
    {"Range": "bytes=0-"}, {"Range": "bytes=0-1"}, {"Range": "bytes=1000-"}, {"Range": "bytes=0-99,200-299"},
    {"Range": "bytes=99999999-"}, {"Range": "nonsense"}, {"Range": "bytes=1000-", "If-Range": '"old"'},
])
def test_partial_requests_get_the_whole_file_and_use_the_permission(admin, backups, headers):  # noqa: F811
    """手機與下載工具可能一開始就帶 Range；一次授權只送一次，所以送出完整檔案，並說明不支援分段。"""
    job = backups.ready()
    assert _reason(admin.get(f"{_url(job)}/download", headers=headers)) == (403, "step_up_required")  # 續傳不能略過驗證
    _allow(admin, job)
    done = admin.get(f"{_url(job)}/download", headers=headers)
    assert done.status_code == 200 and done.content == job.path.read_bytes()
    assert done.headers["accept-ranges"] == "none" and "content-range" not in done.headers
    assert _reason(admin.get(f"{_url(job)}/download", headers=headers)) == (403, "step_up_required")


def test_head_does_not_use_the_permission(admin, backups):  # noqa: F811
    job = backups.ready()
    _allow(admin, job)
    assert admin.head(f"{_url(job)}/download").status_code == 405
    assert admin.get(f"{_url(job)}/download").status_code == 200


def _stream(client, job, on_first_chunk, stop_after=None):
    """直接呼叫服務：收到第一塊時執行 on_first_chunk，再繼續收；stop_after 塊之後斷線。"""
    chunks, started = [], {}

    async def scenario():
        gone = asyncio.Event()

        async def receive():
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                started.update(status=message["status"])
            elif message.get("body"):
                chunks.append(message["body"])
                if len(chunks) == 1:
                    await asyncio.to_thread(on_first_chunk)
                if len(chunks) == stop_after:
                    gone.set()
                    raise OSError("連線中斷")

        cookies = "; ".join(f"{name}={value}" for name, value in client.cookies.items())
        path = f"{_url(job)}/download"
        await main.app({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "client": ("198.51.100.7", 1),
            "server": ("testserver", 80), "headers": [(b"host", b"testserver"), (b"cookie", cookies.encode())],
        }, receive, send)

    try:
        asyncio.run(asyncio.wait_for(scenario(), WAIT))
    except Exception:
        if stop_after is None:
            raise
    return started.get("status"), b"".join(chunks)


@pytest.mark.parametrize("ending", ["expired", "logout"])
def test_download_that_already_started_is_not_cut_off(admin, backups, monkeypatch, ending):  # noqa: F811
    job = backups.ready()
    content = job.path.read_bytes()
    _allow(admin, job)
    status, received = _stream(admin, job, lambda: ENDINGS[ending](admin, monkeypatch))
    assert status == 200 and len(content) > 4 * 64 * 1024 and received == content
    assert job.downloads == 0


def _remove(manager, how):
    if how == "deleted":
        assert manager.delete(next(iter(manager._jobs)), "admin")
    elif how == "replaced":
        manager.ready()
    else:
        for job in manager._jobs.values():
            job.expires_at = 1
        assert manager.expire() == 1


@pytest.mark.parametrize("how", ["deleted", "expired", "replaced"])
def test_backup_that_vanishes_while_the_permission_is_checked_is_reported(admin, backups, monkeypatch, how):  # noqa: F811
    """已確認備份存在、正在核對授權時，備份被刪除、清除或取代：說明找不到，不能是 500。"""
    job = backups.ready()
    _allow(admin, job)
    gate = Gate(monkeypatch, mfa_tickets, "take_download")
    gone = interrupt(gate, lambda: admin.get(f"{_url(job)}/download"), lambda: _remove(backups, how))
    assert gone.status_code == 404 and "重新建立" in gone.json()["detail"]
    assert job.downloads == 0 and not job.path.exists()


def test_backup_deleted_after_the_download_began_is_sent_completely_then_removed(admin, backups, monkeypatch):  # noqa: F811
    """開始下載但還沒打開檔案時被刪除：這次下載完整送出，結束後檔案清除，金鑰立即失效。"""
    job = backups.ready()
    content = job.path.read_bytes()
    _allow(admin, job)
    begin = backups.begin_download
    monkeypatch.setattr(backups, "begin_download", lambda item: begin(item) and backups.delete(item.id, "admin"))
    done = admin.get(f"{_url(job)}/download")
    assert done.status_code == 200 and done.content == content
    assert not job.path.exists() and job.key == b"" and job.downloads == 0


def test_interrupted_download_needs_a_new_verification_but_not_a_new_backup(admin, backups):  # noqa: F811
    job = backups.ready()
    _allow(admin, job)
    status, received = _stream(admin, job, lambda: None, stop_after=2)
    assert status == 200 and 0 < len(received) < job.size
    assert job.downloads == 0 and job.state == "ready"
    resumed = admin.get(f"{_url(job)}/download", headers={"Range": f"bytes={len(received)}-"})
    assert _reason(resumed) == (403, "step_up_required")
    _allow(admin, job)
    assert admin.get(f"{_url(job)}/download").content == job.path.read_bytes()


def test_download_permission_belongs_to_one_login_one_backup_and_ends_with_logout(admin, backups):  # noqa: F811
    job = backups.ready()
    device = _sign_in("admin", ADMIN, admin.secret)
    _allow(admin, job)
    assert _reason(device.get(f"{_url(job)}/download")) == (403, "step_up_required")
    newer = backups.ready()  # 取代舊的那份
    assert _reason(admin.get(f"{_url(newer)}/download")) == (403, "step_up_required")
    _allow(admin, newer)
    _log_out(admin)()
    assert admin.get(f"{_url(newer)}/download").status_code == 401
    again = _sign_in("admin", ADMIN, admin.secret)
    assert _reason(again.get(f"{_url(newer)}/download")) == (403, "step_up_required")


def test_parallel_downloads_use_the_permission_once(admin, backups):  # noqa: F811
    job = backups.ready()
    _allow(admin, job)
    tabs, barrier = [_same_browser(admin) for _ in range(4)], threading.Barrier(4)

    def download(tab):
        barrier.wait(WAIT)
        return tab.get(f"{_url(job)}/download", headers={"Range": "bytes=0-"}).status_code

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(download, tabs)) == [200, 403, 403, 403]


# ── 備份：取消與刪除 ──

def test_finished_backup_is_deleted_only_after_verification(admin, staff, backups):  # noqa: F811
    job = backups.ready()
    grant(admin.cookies["pb_session"])
    assert _send(staff, "DELETE", _url(job), **_staff_proof(staff)).status_code == 403
    assert _send(admin, "DELETE", _url(job)).status_code == 400
    assert _reason(_send(admin, "DELETE", _url(job), password=ADMIN)) == (403, "step_up_required")
    assert job.path.is_file()
    assert _send(admin, "DELETE", _url(job), **_proof(admin)).json() == {"job": None}
    assert not job.path.exists() and job.key == b""


def test_backup_being_created_is_cancelled_without_verification(admin, backups):  # noqa: F811
    job = backups.prepare("admin", False)
    assert _send(admin, "DELETE", _url(job)).json()["job"]["state"] == "cancelled"
    assert _send(admin, "DELETE", _url(job)).status_code == 404


def test_cancel_never_deletes_a_backup_that_just_finished(admin, backups, monkeypatch):  # noqa: F811
    """按取消時還在建立，寫入前剛好完成：沒有再次驗證，不能變成刪除。"""
    job = backups.prepare("admin", False)
    gate = Gate(monkeypatch, account_lock, "acquire")
    refused = interrupt(gate, lambda: _send(admin, "DELETE", _url(job)), lambda: backups.run(job))
    assert refused.status_code == 409 and "再次驗證" in refused.json()["detail"]
    assert job.state == "ready" and job.path.is_file() and job.key


@pytest.mark.parametrize("state", ["running", "ready"])
def test_logout_stops_a_waiting_cancel_or_delete(admin, backups, monkeypatch, state):  # noqa: F811
    job = backups.prepare("admin", False) if state == "running" else backups.ready()
    proof = {} if state == "running" else _proof(admin)
    gate = Gate(monkeypatch, account_lock, "acquire", 1 if state == "running" else 2)
    assert interrupt(gate, lambda: _send(admin, "DELETE", _url(job), **proof), _log_out(admin)).status_code == 401
    assert job.state == state and job.key


# ── 只宣告不算驗證 ──

ENFORCED = [key for key in RUNNABLE if route_security.ROUTES[key].check == route_security.EVERY]


@pytest.mark.parametrize("key", ENFORCED)
def test_answer_is_withheld_when_a_route_skips_its_verification(world, monkeypatch, caplog, key):  # noqa: F811
    """模擬路由漏了 confirm()：只接上相依項目不算驗證過，成功的回應（例如金鑰）不會送出。"""
    monkeypatch.setattr(step_up.Confirmation, "_passed", lambda self: step_up.ConfirmedPermit(self._login))
    refused = _run(world, key, **_proof(world, key))
    assert refused.status_code == 403 and "沒有完成再次驗證" in refused.json()["detail"]
    assert b"k" * 16 not in refused.content and "已攔下" in caplog.text


@pytest.mark.parametrize("key", [key for key in RUNNABLE if key[1] not in ("/api/admin/step-up", "/api/admin/backup/{job_id}/download")])
def test_logout_right_after_verification_stops_every_operation(world, monkeypatch, key):  # noqa: F811
    """驗證剛通過、還沒寫入時登出：每一個操作在寫入前都要再確認一次。"""
    real, before = step_up.Confirmation._passed, []

    def passed(self):
        permit = real(self)
        mfa_tickets.end_session(self.token)
        before.append(auth._ACCOUNTS_FILE.read_bytes())
        return permit

    monkeypatch.setattr(step_up.Confirmation, "_passed", passed)
    proof = _proof(world, key)
    assert _run(world, key, **proof).status_code == 401
    assert world.writes == [] and [auth._ACCOUNTS_FILE.read_bytes()] == before and not mfa_tickets._enrollments


def test_routes_marked_every_time_only_write_with_a_confirmed_permit():
    """每次驗證的處理函式都要等待 confirm…()，而且不能自己建立只代表登入的 SessionPermit。"""
    for key, rule in route_security.ROUTES.items():
        if rule.check not in (route_security.EVERY, route_security.DEPENDS):
            continue
        module, name = rule.handler.split(".")
        routes = import_module(f"app.routes.{module}")
        source = inspect.getsource(getattr(routes, name))
        if "await _planned(request, pb_session, verification," in source:  # 取件場次共用的驗證與提交
            source += inspect.getsource(routes._planned)
        awaited = [ast.unparse(node.value) for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Await)]
        assert any(call.startswith("verification.confirm") for call in awaited), key
        if rule.check == route_security.EVERY:
            assert "SessionPermit(" not in source, key
        else:
            shared = inspect.getsource(routes._confirmed) if "await _confirmed(request, permit," in source else ""  # 取件的共用提交點
            assert rule.when and "sensitive_change(" in source + shared, key
    assert len(EVERY_TIME) >= 18


def test_verified_state_cannot_be_reused_or_sent_by_the_browser(world):  # noqa: F811
    request_state = {"confirmation": {"confirmed": True}, "confirmed": True}
    refused = _run(world, ("POST", "/api/admin/backup"), password=ADMIN, **request_state)
    assert _reason(refused) == (403, "step_up_required") and world.writes == []


# ── 客人功能與背景工作不受影響 ──

def test_service_restart_still_brings_the_tunnel_back_without_asking(admin, tunnel):  # noqa: F811
    """已核准啟動過的通道，服務重開或意外中斷後仍會自動恢復（既有的部署需求）。"""
    grant(admin.cookies["pb_session"])
    assert _start(admin).status_code == 200
    tunnels.shutdown()
    auth._sessions.clear()
    tunnels.load()
    tunnels.check()
    assert tunnel.running["ngrok"]
    assert ngrok_manager.is_active()


# ── 密碼長度 ──

@pytest.mark.parametrize("length, accepted", [(256, True), (257, False)])
def test_new_passwords_have_one_length_limit(admin, staff, length, accepted):  # noqa: F811
    grant(admin.cookies["pb_session"])
    password = "p" * length
    added = post(admin, "/api/admin/accounts", username="long", password=password)
    changed = _send(staff, "PUT", "/api/admin/accounts/password", username="staff", new_password=password,
                    current_password=STAFF, code=_staff_proof(staff)["code"])
    assert [added.status_code, changed.status_code] == ([200, 200] if accepted else [400, 400])
    if accepted:
        login = _sign_in("staff", password, staff.secret)
        code = _staff_proof(staff)["code"]
        assert post(login, DELETE_PHOTOS, filenames=["none.jpg"], password=password, code=code).status_code == 200
    else:
        assert "最多 256 個字元" in added.json()["detail"] and "最多 256 個字元" in changed.json()["detail"]


def test_older_longer_password_can_still_verify_and_be_replaced(staff):  # noqa: F811
    """以前沒有上限：已經設得更長的帳號不能被鎖在再次驗證之外。"""
    older = "o" * 1000
    with auth.edit_accounts() as edit:
        edit.find("staff").update(auth.new_password_fields(older))
        edit.save()
    login = _sign_in("staff", older, staff.secret)
    proof = {**_staff_proof(staff), "password": older}
    assert post(login, DELETE_PHOTOS, filenames=["none.jpg"], **proof).status_code == 200
    assert _send(login, "PUT", "/api/admin/accounts/password", username="staff", new_password=STAFF,
                 current_password=older, code=_staff_proof(staff)["code"]).status_code == 200
