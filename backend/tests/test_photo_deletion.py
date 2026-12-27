"""後台刪除照片的數量限制、並行與不阻塞服務（app/photo_deletion.py）。

競爭條件以 Gate（Event）指定誰先執行；照片是真的檔案，取件碼與統計走正式的流程。
"""
import asyncio
import threading
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from app import (
    account_lock, app_state, auth, config, main, photo_deletion, photo_library, photo_stats, pickup_codes, site_settings,
    step_up, thumbnails,
)
from app.routes import incoming
from app.restore_jobs import STATE_RESTORING, STATE_UPLOADING
from mfa_helpers import fresh_totp, post
from race_helpers import WAIT, Gate, interrupt
from test_mfa_login import ADMIN, STAFF, _password, accounts, admin, staff  # noqa: F401
from test_mfa_races import _log_out, _send
from test_step_up import _proof

DELETE, ALL = "/api/admin/incoming/delete", "/api/admin/incoming"
LIMIT, WINDOW = config.STAFF_DELETE_LIMIT, config.STAFF_DELETE_WINDOW_SECONDS


@pytest.fixture
def library(admin, staff, tmp_path, monkeypatch):  # noqa: F811
    """120 張真的檔案，都有取件碼、縮圖與待取件紀錄。"""
    for name, folder in (("INCOMING_DIR", "incoming"), ("THUMB_DIR", "thumbs")):
        (tmp_path / folder).mkdir()
        monkeypatch.setattr(config, name, tmp_path / folder)
    for name in ("PHOTO_CODES_FILE", "GALLERY_HIDDEN_FILE"):
        monkeypatch.setattr(config, name, tmp_path / getattr(config, name).name)
    monkeypatch.setattr(pickup_codes, "code_by_file", {})
    monkeypatch.setattr(pickup_codes, "code_to_file", {})
    monkeypatch.setattr(site_settings, "gallery_hidden_cache", None)
    monkeypatch.setattr(photo_deletion, "_recent", {})
    names = [f"p{number:03}.jpg" for number in range(120)]
    for name in names:
        (config.INCOMING_DIR / name).write_bytes(b"x")
        (config.THUMB_DIR / f"{name}.thumb.webp").write_bytes(b"t")
    pickup_codes.assign_codes(names)
    photo_stats.record_captures(names, "camera")
    site_settings.set_gallery_hidden(names[0], True)
    return names


def left():
    return sorted(path.name for path in config.INCOMING_DIR.iterdir())


def consistent():
    """照片、縮圖、取件碼（記憶體與檔案）、待取件統計都對得上。"""
    names = set(left())
    assert {path.name.removesuffix(".thumb.webp") for path in config.THUMB_DIR.iterdir()} == names
    assert set(pickup_codes.code_by_file) == set(pickup_codes.code_to_file.values()) == names
    assert set(photo_stats._cache["pending"]) == names
    assert site_settings.load_gallery_hidden() <= names
    pickup_codes.load_photo_codes()
    assert set(pickup_codes.code_by_file) == names
    assert not photo_deletion.in_progress() and not photo_deletion._reserved
    return True


def batch(client, names):
    password, user = (ADMIN, "admin") if client.name == "admin" else (STAFF, "staff")
    return post(client, DELETE, filenames=list(names), password=password, code=fresh_totp(user, client.secret))


def single(client, name):
    return _send(client, "DELETE", f"{ALL}/{name}")


@pytest.fixture(autouse=True)
def _names(admin, staff):  # noqa: F811
    admin.name, staff.name = "admin", "staff"


def _refused(response, text):
    assert response.status_code == 403 and text in response.json()["detail"], response.text


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=5000.0)
    monkeypatch.setattr(photo_deletion, "time", SimpleNamespace(monotonic=lambda: now.value))
    return now


# ── 10 分鐘 50 張 ──

def test_fifty_are_allowed_and_one_more_is_refused_completely(staff, library):  # noqa: F811
    _refused(batch(staff, library[:LIMIT + 1]), "最多刪除 50 張")
    assert len(left()) == 120 and consistent()
    assert batch(staff, library[:LIMIT]).json()["count"] == LIMIT
    _refused(batch(staff, library[60:61]), "已刪除 50 張，還能刪除 0 張")
    _refused(single(staff, library[60]), "最多刪除 50 張")
    assert left() == library[LIMIT:] and consistent()


def test_single_and_batch_deletions_are_counted_together(staff, library):  # noqa: F811
    for name in library[:3]:
        assert single(staff, name).status_code == 200
    _refused(batch(staff, library[10:10 + LIMIT - 2]), "已刪除 3 張，還能刪除 47 張")
    assert batch(staff, library[10:10 + LIMIT - 3]).status_code == 200
    _refused(single(staff, library[100]), "還能刪除 0 張")
    assert len(left()) == 120 - LIMIT and consistent()


def test_window_rolls_and_each_deletion_ends_exactly_after_ten_minutes(staff, library, clock):  # noqa: F811
    assert batch(staff, library[:20]).status_code == 200
    clock.value += 300
    assert batch(staff, library[20:50]).status_code == 200
    clock.value += WINDOW - 300 - 0.001
    _refused(single(staff, library[50]), "還能刪除 0 張")
    clock.value += 0.001  # 第一批滿 10 分鐘；第二批還沒
    _refused(batch(staff, library[50:71]), "已刪除 30 張，還能刪除 20 張")
    assert batch(staff, library[50:70]).status_code == 200
    assert len(left()) == 50 and consistent()


def test_refused_batch_does_not_use_the_code_and_is_audited(staff, library, monkeypatch):  # noqa: F811
    entries = []
    monkeypatch.setattr(app_state.audit_log, "record", lambda **entry: entries.append(entry))
    code = fresh_totp("staff", staff.secret)
    _refused(post(staff, DELETE, filenames=library[:51], password=STAFF, code=code), "最多刪除")
    assert post(staff, DELETE, filenames=library[:2], password=STAFF, code=code).status_code == 200
    assert [(e["actor"], e["status"]) for e in entries] == [("staff", 403), ("staff", 200)]
    assert "最多刪除" in entries[0]["detail"]["reason"] and entries[1]["detail"]["count"] == 2


def test_limit_follows_the_account_not_the_login_or_address(staff, library):  # noqa: F811
    assert batch(staff, library[:30]).status_code == 200
    other = _password("staff", STAFF)  # 另一台裝置重新登入
    assert post(other, "/api/auth/mfa/verify", code=fresh_totp("staff", staff.secret)).status_code == 200
    other.name, other.secret = "staff", staff.secret
    _refused(batch(other, library[30:51]), "已刪除 30 張")
    _send(staff, "POST", "/api/auth/logout")
    assert batch(other, library[30:50]).status_code == 200
    _refused(single(other, library[50]), "還能刪除 0 張")
    assert consistent()


def test_missing_photos_are_not_counted(staff, library):  # noqa: F811
    missing = [f"gone{number}.jpg" for number in range(100)]
    done = batch(staff, missing + library[:LIMIT])
    assert done.json()["count"] == LIMIT and consistent()


def test_photos_that_could_not_be_deleted_are_not_counted_and_keep_their_code(staff, library, monkeypatch):  # noqa: F811
    real = type(config.INCOMING_DIR).unlink
    locked = set(library[:10])

    def unlink(path, *args, **kwargs):
        if path.parent == config.INCOMING_DIR and path.name in locked:
            raise PermissionError(13, "in use", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(type(config.INCOMING_DIR), "unlink", unlink)
    done = batch(staff, library[:LIMIT]).json()
    assert done["count"] == 40 and len(done["errors"]) == 10 and str(config.INCOMING_DIR) not in str(done["errors"])
    assert single(staff, library[0]).status_code == 500
    assert set(left()) >= locked and consistent()
    locked.clear()
    assert batch(staff, library[:10]).json()["count"] == 10  # 失敗的沒有算進 50 張
    _refused(single(staff, library[60]), "還能刪除 0 張")


def test_admin_has_no_limit_but_still_verifies(admin, library):  # noqa: F811
    assert post(admin, DELETE, filenames=library[:100], password=ADMIN).status_code == 403
    assert batch(admin, library[:100]).json()["count"] == 100
    assert batch(admin, library[100:]).json()["count"] == 20  # 可以刪到一張不剩
    assert left() == [] and consistent()


# ── 最後一張 ──

def test_sub_account_never_empties_a_small_event(staff, admin, library):  # noqa: F811
    assert batch(admin, library[3:]).status_code == 200
    (config.INCOMING_DIR / "raw.heic").write_bytes(b"h")  # 不能使用的檔案不算照片
    _refused(batch(staff, library[:3]), "最後一張")
    assert batch(staff, library[:2]).status_code == 200
    _refused(single(staff, library[2]), "最後一張")
    _refused(batch(staff, [library[2], "raw.heic"]), "最後一張")
    assert left() == [library[2], "raw.heic"]
    assert single(staff, "raw.heic").status_code == 200
    assert single(admin, library[2]).status_code == 200 and left() == [] and consistent()


# ── 並行 ──

def _deleting(monkeypatch):
    return Gate(monkeypatch, photo_deletion, "_delete_files")


def test_deletion_in_progress_already_counts(staff, library, monkeypatch):  # noqa: F811
    """第一批還在刪除檔案時，同帳號的第二個請求就要算進去。"""
    second = []
    gate = _deleting(monkeypatch)
    first = interrupt(gate, lambda: batch(staff, library[:30]), lambda: second.extend(
        [batch(staff, library[30:51]), batch(staff, library[30:50]), single(staff, library[60])]))
    assert first.json()["count"] == 30
    _refused(second[0], "已刪除 30 張")
    assert second[1].json()["count"] == 20
    _refused(second[2], "還能刪除 0 張")
    assert len(left()) == 70 and consistent()


def test_many_requests_at_once_delete_exactly_the_limit(staff, library, monkeypatch):  # noqa: F811
    """60 個單張刪除同時到達提交點，只有 50 個成功。和正式服務一樣都在同一個事件迴圈，前面的還在刪檔案時後面的已經在排隊。"""
    barrier, real = threading.Barrier(4), account_lock.acquire
    deleting, most = [], []

    def unlink(names):
        deleting.append(names)
        most.append(len(deleting))
        try:
            return delete(names)
        finally:
            deleting.remove(names)

    delete = photo_deletion._delete_files
    monkeypatch.setattr(photo_deletion, "_delete_files", unlink)

    def acquire(*args):
        try:
            barrier.wait(2)
        except threading.BrokenBarrierError:
            pass
        return real(*args)

    monkeypatch.setattr(account_lock, "acquire", acquire)

    async def together():
        async with _http(staff) as http:
            headers = {"X-CSRF-Token": (await http.get("/api/auth/csrf")).json()["token"]}
            return await asyncio.gather(*(http.delete(f"{ALL}/{name}", headers=headers) for name in library[:60]))

    codes = [response.status_code for response in asyncio.run(together())]
    assert (codes.count(200), codes.count(403)) == (LIMIT, 10)
    assert max(most) > 1
    assert len(left()) == 120 - LIMIT and consistent()


def test_two_requests_cannot_each_leave_the_other_photo(staff, admin, library, monkeypatch):  # noqa: F811
    batch(admin, library[2:])
    second = []
    first = interrupt(_deleting(monkeypatch), lambda: single(staff, library[0]), lambda: second.append(single(staff, library[1])))
    assert first.status_code == 200
    _refused(second[0], "最後一張")
    assert left() == [library[1]] and consistent()


def test_same_photo_twice_is_deleted_and_counted_once(staff, library, monkeypatch):  # noqa: F811
    second = []
    first = interrupt(_deleting(monkeypatch), lambda: single(staff, library[0]), lambda: second.append(single(staff, library[0])))
    assert (first.status_code, second[0].status_code) == (200, 404)
    assert batch(staff, library[1:LIMIT]).status_code == 200 and consistent()


def test_limit_is_checked_again_after_verification(staff, library, monkeypatch):  # noqa: F811
    """驗證密碼期間，同帳號的另一個請求用掉了額度：提交時整批拒絕。"""
    gate = Gate(monkeypatch, step_up.Confirmation, "_passed")
    monkeypatch.setattr(step_up.Confirmation, "_passed", lambda self: gate(self))
    late = interrupt(gate, lambda: batch(staff, library[:LIMIT]), lambda: single(staff, library[100]))
    _refused(late, "已刪除 1 張")
    assert len(left()) == 119 and consistent()


def test_logout_before_a_single_deletion_is_approved_keeps_the_photo(staff, library, monkeypatch):  # noqa: F811
    gate = Gate(monkeypatch, account_lock, "acquire")
    assert interrupt(gate, lambda: single(staff, library[0]), _log_out(staff)).status_code == 401
    assert len(left()) == 120 and consistent()


def test_approved_deletion_finishes_after_logout_and_logout_does_not_wait(admin, library, monkeypatch):  # noqa: F811
    """檔案在提交之後才刪除：這時登出立即生效，已核准的這一批仍會完整做完。"""
    logged_out = []
    proof = _proof(admin)
    done = interrupt(_deleting(monkeypatch), lambda: post(admin, DELETE, filenames=library[:60], **proof),
                     lambda: (_log_out(admin)(), logged_out.append(auth.revocations.acquire(blocking=False)), auth.revocations.release()))
    assert done.json()["count"] == 60 and logged_out == [True]
    assert single(admin, library[70]).status_code == 401 and consistent()


# ── 與備份、重置互斥 ──

def test_backup_and_reset_wait_until_the_deletion_is_done(admin, library, monkeypatch):  # noqa: F811
    refused = []
    started = []
    monkeypatch.setattr(app_state.backup_jobs, "prepare", lambda *args: started.append(args))
    proof = _proof(admin)
    done = interrupt(_deleting(monkeypatch), lambda: post(admin, DELETE, filenames=library[:5], **proof), lambda: refused.extend([
        post(admin, "/api/admin/backup", password=ADMIN, include_sensitive=False),
        post(admin, "/api/admin/reset", password=ADMIN)]))
    assert done.status_code == 200 and not started
    assert [(r.status_code, r.json()["detail"]) for r in refused] == [(409, "正在刪除照片，請稍後再試")] * 2


def test_backup_started_during_verification_stops_the_deletion(admin, library, monkeypatch):  # noqa: F811
    gate = Gate(monkeypatch, step_up.Confirmation, "_passed")
    monkeypatch.setattr(step_up.Confirmation, "_passed", lambda self: gate(self))
    late = interrupt(gate, lambda: batch(admin, library[:5]),
                     lambda: monkeypatch.setattr(app_state.backup_jobs, "running", lambda: object()))
    assert late.status_code == 409 and len(left()) == 120


@pytest.mark.parametrize("scope", ["單張", "批次", "清空"])
@pytest.mark.parametrize("job", ["重置", "維護", "還原"])
def test_reset_or_restore_that_started_first_stops_the_deletion(admin, library, monkeypatch, scope, job):  # noqa: F811
    """刪除已通過 middleware 與驗證、還沒到提交點時，重置或還原先開始。"""
    begin = {
        "重置": lambda: monkeypatch.setattr(app_state, "reset_active", True),
        "維護": lambda: monkeypatch.setattr(app_state, "maintenance_active", True),
        "還原": lambda: monkeypatch.setattr(app_state.restore_jobs, "_pending", SimpleNamespace(state=STATE_RESTORING)),
    }[job]
    delete = {
        "單張": lambda: single(admin, library[0]), "批次": lambda: batch(admin, library[:5]),
        "清空": lambda: _send(admin, "DELETE", ALL, **_proof(admin)),
    }[scope]
    late = interrupt(Gate(monkeypatch, incoming, "_approve_deletion"), delete, begin)
    assert late.status_code == 409 and len(left()) == 120 and consistent()


@pytest.mark.parametrize("who, confirmed_first", [("admin", False), ("staff", False), ("admin", True)])
def test_confirmation_covers_only_the_backup_that_was_running(admin, staff, library, monkeypatch, who, confirmed_first):  # noqa: F811
    """帶著確認標頭的請求在等待時，另一份備份開始建立：沒有人確認過要停止它。

    confirmed_first：進來時已經有一份備份並確認停止，等待期間換成另一份。
    """
    client, jobs, cancelled = {"admin": admin, "staff": staff}[who], app_state.backup_jobs, []
    running = [SimpleNamespace(id="A")] if confirmed_first else []
    monkeypatch.setattr(jobs, "running", lambda: running[-1] if running else None)
    monkeypatch.setattr(jobs, "cancel_running", lambda *args: cancelled.append(args))
    monkeypatch.setattr(jobs, "discard_changed", lambda job: False)
    client.headers[config.BACKUP_CANCEL_CONFIRM_HEADER] = "1"
    late = interrupt(Gate(monkeypatch, incoming, "_approve_deletion"), lambda: single(client, library[0]),
                     lambda: running.append(SimpleNamespace(id="B")))
    assert late.status_code == 409 and len(left()) == 120 and not cancelled


def test_confirmed_backup_is_stopped_before_files_are_deleted(admin, library, monkeypatch):  # noqa: F811
    job, order, delete = SimpleNamespace(id="A"), [], photo_deletion._delete_files
    monkeypatch.setattr(app_state.backup_jobs, "running", lambda: job)
    monkeypatch.setattr(app_state.backup_jobs, "cancel_running", lambda *args: order.append("停止備份"))
    monkeypatch.setattr(app_state.backup_jobs, "discard_changed", lambda _job: False)
    monkeypatch.setattr(photo_deletion, "_delete_files", lambda names: order.append("刪除") or delete(names))
    assert single(admin, library[0]).status_code == 409 and not order
    admin.headers[config.BACKUP_CANCEL_CONFIRM_HEADER] = "1"
    assert single(admin, library[0]).status_code == 200 and order == ["停止備份", "刪除"]


def test_folder_named_like_a_photo_does_not_count_as_one(staff, admin, library):  # noqa: F811
    assert batch(admin, library[1:]).status_code == 200
    (config.INCOMING_DIR / "folder.jpg").mkdir()
    _refused(single(staff, library[0]), "最後一張")
    assert admin.get("/api/admin/incoming").json()["total"] == 1


def test_uploading_a_backup_does_not_stop_deletions(admin, library, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app_state.restore_jobs, "_pending", SimpleNamespace(state=STATE_UPLOADING))
    assert single(admin, library[0]).status_code == 200


# ── 不阻塞服務、不死結 ──

def _http(client):
    transport = httpx.ASGITransport(app=main.app, client=("198.51.100.7", 1234))
    return httpx.AsyncClient(transport=transport, base_url="http://testserver", cookies=dict(client.cookies))


def test_guests_and_logins_are_served_while_files_are_being_deleted(admin, library, monkeypatch):  # noqa: F811
    proof, gate = _proof(admin), Gate(monkeypatch, thumbnails, "delete_photo_thumbs", 3)  # 停在刪除第三張的途中

    async def scenario():
        async with _http(admin) as http:
            headers = {"X-CSRF-Token": (await http.get("/api/auth/csrf")).json()["token"]}
            deleting = asyncio.create_task(http.post(DELETE, headers=headers, json={"filenames": library[:20], **proof}))
            await asyncio.to_thread(gate.wait)
            for path in ("/app", "/pickup", "/health/live", "/api/admin/incoming"):
                assert (await asyncio.wait_for(http.get(path), WAIT)).status_code == 200, path
            async with _http(admin) as guest:
                guest.cookies.clear()
                token = (await guest.get("/api/auth/csrf")).json()["token"]
                login = await asyncio.wait_for(guest.post("/api/auth/login", headers={"X-CSRF-Token": token},
                                                          json={"username": "staff", "password": STAFF}), WAIT)
                assert login.status_code == 200
            assert not deleting.done()
            gate.open()
            return await asyncio.wait_for(deleting, WAIT)

    assert asyncio.run(scenario()).json()["count"] == 20 and consistent()


def test_cancelled_request_still_cleans_up_everything(admin, library, monkeypatch):  # noqa: F811
    gate = _deleting(monkeypatch)
    identity = auth.identity_of(auth.find_account("admin"))

    async def scenario():
        request = asyncio.create_task(photo_deletion.carry_out(photo_deletion.reserve(identity, library[:10])))
        await asyncio.to_thread(gate.wait)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        gate.open()
        await asyncio.wait_for(asyncio.gather(*photo_deletion._running), WAIT)

    asyncio.run(scenario())
    assert len(left()) == 110 and consistent()


def test_new_photo_arriving_during_a_deletion_keeps_its_code(admin, library, monkeypatch):  # noqa: F811
    def arrive():
        (config.INCOMING_DIR / "new.jpg").write_bytes(b"n")
        (config.THUMB_DIR / "new.jpg.thumb.webp").write_bytes(b"t")
        pickup_codes.assign_code("new.jpg")
        photo_stats.record_capture("new.jpg", "camera")

    done = interrupt(_deleting(monkeypatch), lambda: _send(admin, "DELETE", ALL, **_proof(admin)), arrive)
    assert done.json()["count"] == 120 and left() == ["new.jpg"] and consistent()


def test_error_while_updating_records_releases_the_reservation(admin, library, monkeypatch):  # noqa: F811
    with monkeypatch.context() as patch:
        patch.setattr(photo_library, "forget_records", lambda names: (_ for _ in ()).throw(OSError("disk full")))
        assert single(admin, library[0]).status_code == 500
    assert not photo_deletion.in_progress() and not photo_deletion._reserved
