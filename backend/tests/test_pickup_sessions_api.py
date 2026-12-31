"""限時場次的後台 API：權限表的每一格、再次驗證的範圍、版本衝突、操作紀錄，以及對客人入口與其他功能的影響。"""
import asyncio
import json
import secrets
import time

import pytest
from fastapi.testclient import TestClient

from app import app_state, auth, config, main, photo_library, pickup_access, pickup_data, pickup_sessions, site_settings, step_up, tunnels, watcher, web
from mfa_helpers import fresh_totp, grant, post
from pickup_helpers import HOUR, host_time, move, name_of, open_session, session, shop  # noqa: F401 — fixture 由 pytest 依名稱取用
from test_mfa_login import ADMIN, STAFF, accounts, admin, staff  # noqa: F401
from test_pickup_admin import PICKUP, _forget_attempts, _jpeg, _line, _public, _upload, desk  # noqa: F401

UNLIMITED = pickup_data.UNLIMITED


@pytest.fixture
def floor(desk, host_time):  # noqa: F811
    """現場：一個限時場次，shot 在場次裡，old 是之前不限期限的。"""
    desk.time, desk.old = host_time, desk.names["active"]
    desk.id, desk.shot = open_session(), name_of(20)
    desk.codes["photo"] = desk.take(desk.shot, _jpeg("green"))
    pickup_access.check_expiry()  # desk 裡原本就過期的那一張
    return desk


def _proof(client):
    return {"password": ADMIN, "code": fresh_totp("admin", client.secret)}


def _shown(client):
    return client.get(f"{PICKUP}/sessions").json()


def _target(*names):
    return [{"filename": name, "version": pickup_access.photo_state(name)["pickup_version"]} for name in names]


def _requests(floor):
    """每個操作目前正確的要求內容：名稱 → (路徑, 內容)。"""
    now, target = int(time.time()), {"session_id": floor.id, "version": session(floor.id)["version"]}
    return {
        "create": ("sessions", {"name": "下半場", "ends_at": now + 5 * HOUR, "grace_hours": 24, "request_id": secrets.token_hex(16),
                                "intake": pickup_access.intake_version()}),
        "end": ("sessions/change", {**target, "ends_at": now, "grace_hours": 1}),
        "shorten": ("sessions/change", {**target, "ends_at": now + HOUR, "grace_hours": 0}),
        "extend": ("sessions/change", {**target, "ends_at": now + 9 * HOUR, "grace_hours": 1}),
        "revoke": ("sessions/revoke", target),
        "move looser": ("move", {"photos": _target(floor.shot), "session_id": UNLIMITED}),
        "move tighter": ("move", {"photos": _target(floor.old), **target}),
        "limit longer": ("limit", {**_target(floor.shot)[0], "until": now + 20 * HOUR}),
        "limit shorter": ("limit", {**_target(floor.shot)[0], "until": now + HOUR}),
        "unlimited": ("intake", {"policy": "unlimited", "version": pickup_access.intake_version()}),
    }


def _send(client, floor, action, **extra):
    path, body = _requests(floor)[action]
    return post(client, f"{PICKUP}/{path}", **{**body, **extra})


# 第 5 節的權限表：操作 → 場次還沒過期、已經過期時需要的再次驗證
NOTHING, SCOPE, EVERY = "none", "10 minutes", "every"
TABLE = {
    "create": (NOTHING, NOTHING), "end": (NOTHING, None), "shorten": (NOTHING, EVERY), "extend": (SCOPE, EVERY), "revoke": (EVERY, EVERY),
    "move looser": (EVERY, EVERY), "move tighter": (NOTHING, None), "limit longer": (SCOPE, EVERY), "limit shorter": (NOTHING, EVERY),
    "unlimited": (EVERY, EVERY),
}


@pytest.mark.parametrize("name, expired", [(name, expired) for name, needs in TABLE.items() for expired in (False, True) if needs[expired]])
def test_every_cell_of_the_permission_table(floor, staff, name, expired):  # noqa: F811
    if expired:
        floor.time.go(3 * HOUR)
    client, before = floor.admin, floor.access()
    assert _send(TestClient(main.app), floor, name).status_code == 401
    refused = _send(staff, floor, name, password=STAFF, code=fresh_totp("staff", staff.secret))
    assert refused.status_code == 403 and floor.access() == before
    needs = TABLE[name][expired]
    token = client.cookies["pb_session"]
    grant(token, step_up.ACCOUNTS, step_up.CONNECTIONS, step_up.REISSUE)  # 其他操作的驗證不能用在這裡
    if needs != NOTHING:
        refused = _send(client, floor, name)
        assert refused.status_code in (400, 403, 422), refused.text
        if needs == SCOPE:
            assert refused.json()["scope"] == "pickup-extend"
        grant(token, step_up.EXTEND)
        if needs == EVERY:
            assert _send(client, floor, name).status_code in (400, 403, 422)
            assert _send(client, floor, name, password=ADMIN).json()["reason"] == "step_up_required"
        assert floor.access() == before
    done = _send(client, floor, name, **(_proof(client) if needs == EVERY else {}))
    assert done.status_code == 200, done.text
    assert floor.access() != before


def test_creating_while_the_intake_is_unknown_is_verified_every_time(floor):
    data = pickup_access._data.copy()
    data.intake = None
    pickup_access._save_tighter(data, [], [])
    assert _send(floor.admin, floor, "create").status_code in (400, 403)
    assert _send(floor.admin, floor, "create", **_proof(floor.admin)).status_code == 200


def test_confirming_the_clock_is_verified_every_time(floor, staff):  # noqa: F811
    floor.time.adjust(-2 * HOUR)
    shown = _shown(floor.admin)["clock"]
    assert (shown["problem"], shown["expiring"]) == ("behind", 0)
    assert post(staff, f"{PICKUP}/clock", **shown, password=STAFF, code=fresh_totp("staff", staff.secret)).status_code == 403
    assert post(floor.admin, f"{PICKUP}/clock", **shown).status_code == 422
    assert post(floor.admin, f"{PICKUP}/clock", **shown, password=ADMIN).json()["reason"] == "step_up_required"
    assert post(floor.admin, f"{PICKUP}/clock", problem="ahead", expiring=0, offset=shown["offset"], **_proof(floor.admin)).status_code == 409
    assert post(floor.admin, f"{PICKUP}/clock", **shown, **_proof(floor.admin)).json() == {"expired": 0}
    assert _shown(floor.admin)["clock"]["problem"] is None and floor.usable(floor.codes["photo"])


def test_extension_scope_opens_nothing_else(floor, monkeypatch):
    client = floor.admin
    assert post(client, "/api/admin/step-up", scope="pickup-extend", **_proof(client)).status_code == 200
    assert _send(client, floor, "extend").status_code == 200
    assert post(client, f"{PICKUP}/reissue", **_target(floor.old)[0]).json()["reason"] == "step_up_required"
    for path, body in (("/api/admin/accounts", {"username": "new", "password": "new-password-1"}), ("/api/admin/cloudflare/start", {})):
        assert post(client, path, **body).json()["reason"] == "step_up_required"


@pytest.mark.parametrize("name", list(TABLE))
def test_stale_pages_get_409_and_change_nothing(floor, name):
    """N7：每個操作都要帶著畫面看到的版本。"""
    path, body = _requests(floor)[name]
    grant(floor.admin.cookies["pb_session"], step_up.EXTEND)
    pickup_sessions.change(floor.id, session(floor.id)["version"], int(time.time()) + 3 * HOUR, HOUR, None, pickup_sessions.EVERY_TIME)
    for photo in (floor.shot, floor.old):
        pickup_sessions.limit(photo, _target(photo)[0]["version"], int(time.time()) + 30 * HOUR, pickup_sessions.EVERY_TIME)
    before = floor.access()
    response = post(floor.admin, f"{PICKUP}/{path}", **body, **_proof(floor.admin))
    assert response.status_code == 409 and "重新整理" in response.json()["detail"], response.text
    assert floor.access() == before


def test_requests_without_csrf_or_after_logout_change_nothing(floor):
    before = floor.access()
    for name in TABLE:
        path, body = _requests(floor)[name]
        body = {**body, **_proof(floor.admin)}
        assert floor.admin.post(f"{PICKUP}/{path}", json=body).status_code == 403  # 沒有 CSRF 憑證
        token = floor.admin.get("/api/auth/csrf").json()["token"]
        foreign = floor.admin.post(f"{PICKUP}/{path}", json=body, headers={"X-CSRF-Token": token, "Origin": "https://evil.example"})
        assert foreign.status_code == 403
    requests = [(name, *_requests(floor)[name]) for name in TABLE]
    auth.destroy_session(floor.admin.cookies["pb_session"])
    for name, path, body in requests:
        assert post(floor.admin, f"{PICKUP}/{path}", **body).status_code == 401, name
    assert floor.access() == before


@pytest.mark.parametrize("name", ["create", "extend", "move looser", "revoke"])
def test_login_that_ends_before_the_write_changes_nothing(floor, monkeypatch, name):
    before = floor.access()
    grant(floor.admin.cookies["pb_session"], step_up.EXTEND)
    commit = web.sensitive_change

    def logged_out(permit):
        auth.destroy_session(floor.admin.cookies["pb_session"])
        return commit(permit)

    monkeypatch.setattr(web, "sensitive_change", logged_out)
    assert _send(floor.admin, floor, name, **_proof(floor.admin)).status_code in (401, 403)
    assert floor.access() == before


def test_state_that_becomes_stricter_during_verification_is_refused(floor, monkeypatch):
    """核對之後、寫入之前場次剛好過期：延長變成重新開放，10 分鐘的驗證不夠。"""
    grant(floor.admin.cookies["pb_session"], step_up.EXTEND)
    path, body = _requests(floor)["extend"]
    change = pickup_sessions.change

    def late(*args):
        floor.time.go(3 * HOUR, check=False)
        return change(*args)

    monkeypatch.setattr(pickup_sessions, "change", late)
    refused = post(floor.admin, f"{PICKUP}/{path}", **body)
    assert refused.status_code == 409 and not floor.usable(floor.codes["photo"])


@pytest.mark.parametrize("change", [
    {"grace_hours": -1}, {"grace_hours": 721}, {"grace_hours": "24"}, {"ends_at": 1.5}, {"ends_at": -1}, {"name": ""}, {"name": " \t "}, {"name": "x" * 61},
    {"name": "a\u202eb"}, {"request_id": "x"}, {"intake": ""},
])
def test_invalid_session_requests(floor, change):
    before = floor.access()
    assert _send(floor.admin, floor, "create", **change).status_code in (400, 422) and floor.access() == before


def test_terms_must_be_exactly_one_choice(floor):
    for terms in ({}, {"unlimited": False}, {"unlimited": True, "until": 5}, {"until": None}, "unlimited"):
        for path, body in (("open", {"token": "x"}), ("upgrade", {"token": "x"})):
            assert post(floor.admin, f"{PICKUP}/{path}", **body, terms=terms, **_proof(floor.admin)).status_code == 422, terms


def test_lost_records_are_opened_only_with_a_choice(floor):
    config.PICKUP_ACCESS_FILE.unlink()
    floor.restart()
    token = pickup_access.status()["open_token"]
    refused = post(floor.admin, f"{PICKUP}/open", token=token, **_proof(floor.admin))
    assert refused.status_code == 409 and "不限期限" in refused.json()["detail"]
    until = int(time.time()) + HOUR
    assert post(floor.admin, f"{PICKUP}/open", token=token, terms={"until": until}, **_proof(floor.admin)).status_code == 200
    assert pickup_access.photo_state(floor.shot)["pickup_until"] == until


def test_reissue_after_a_whole_session_was_revoked(floor):
    client = floor.admin
    assert _send(client, floor, "revoke", **_proof(client)).json() == {"revoked": 1}
    grant(client.cookies["pb_session"], step_up.REISSUE)
    body = _target(floor.shot)[0]
    assert post(client, f"{PICKUP}/reissue", **body, **_proof(client)).status_code == 409
    terms = {"until": int(time.time()) + HOUR}
    assert post(client, f"{PICKUP}/reissue", **body, terms=terms).status_code in (400, 403)  # 重新開放：每次驗證
    done = post(client, f"{PICKUP}/reissue", **body, terms=terms, **_proof(client))
    assert done.status_code == 200 and floor.usable(done.json()["code"])


# ── 客人看到的與其他功能（A22、A23）──────────────────────────

@pytest.mark.parametrize("state", ["expired", "revoked", "late", "clock"])
def test_every_entrance_refuses_in_the_same_way(floor, state):
    """網頁、原圖、縮圖、下載與 LINE 使用同一個判斷；看不出是過期、停用、延遲還是主機時間異常。"""
    code = floor.codes["photo"]
    assert {response.status_code for response in _public(code).values()} == {200} and code in _line(floor, code)
    thumb = f"/api/photo/{code}/thumb"
    guest = TestClient(main.app)
    assert guest.get(thumb).status_code == 200
    if state == "revoked":
        pickup_sessions.revoke(floor.id, session(floor.id)["version"])
    elif state == "clock":
        floor.time.adjust(-5 * HOUR)
    else:
        floor.time.go(3 * HOUR, check=state == "late")
        if state == "late":
            code = floor.take(name_of(30), _jpeg("navy"))
    _forget_attempts()
    unknown = "NQSUCH"
    for name, response in _public(code).items():
        expected = _public(unknown)[name]
        assert response.status_code == expected.status_code == 404
        assert {key for key in response.headers} == {key for key in expected.headers}
        if name != "取件頁":
            assert response.text.replace(code, "?") == expected.text.replace(unknown, "?")
    _forget_attempts()
    assert guest.get(f"/api/photo/{code}/thumb").content == guest.get(f"/api/photo/{unknown}/thumb").content
    assert _line(floor, code) == _line(floor, unknown)
    assert floor.usable(floor.codes["active"])


def test_expired_codes_count_as_wrong_attempts(floor):
    floor.time.go(3 * HOUR)
    limit, guest = app_state.setting("pickup_fail_limit"), TestClient(main.app)
    assert [guest.get(f"/api/photo/{floor.codes['photo']}").status_code for _ in range(limit + 1)] == [404] * limit + [429]


def test_selfies_are_refused_when_the_session_is_over(floor, monkeypatch):
    monkeypatch.setattr(site_settings, "load_selfie_config", lambda: {"enabled": True})
    floor.time.go(3 * HOUR)
    guest = TestClient(main.app)
    token = guest.get("/api/auth/csrf").json()["token"]
    response = guest.post(f"{config.API_CUSTOMER_PREFIX}/composite", files={"file": ("a.jpg", _jpeg(), "image/jpeg")},
                          headers={"X-CSRF-Token": token})
    assert response.status_code == 503, response.text


def test_sessions_change_nothing_about_the_gallery_tunnels_or_files(floor):
    """A22：到期與整場停用不刪照片、不隱藏公開相簿、不停止通道。"""
    site_settings.save_gallery_config({"enabled": True, "watermark_text": ""})
    files = sorted(path.name for path in config.INCOMING_DIR.iterdir())
    before = (site_settings.load_gallery_hidden(), dict(site_settings.load_gallery_config()), tunnels._wanted, tunnels._approval)
    guest = TestClient(main.app)
    listed = guest.get("/api/gallery").json()
    floor.time.go(3 * HOUR)
    other = open_session("第二天")
    uploaded = _upload(floor.admin)["filename"]
    files.append(uploaded)
    move(other, floor.old)
    pickup_sessions.revoke(other, session(other)["version"])
    assert sorted(path.name for path in config.INCOMING_DIR.iterdir()) == sorted(files)
    assert (site_settings.load_gallery_hidden(), dict(site_settings.load_gallery_config()), tunnels._wanted, tunnels._approval) == before
    photo_library.gallery_list_cache.clear()  # 清單有幾秒的快取
    assert {*listed["photos"], uploaded} == set(guest.get("/api/gallery").json()["photos"])


# ── 顯示給管理員的內容（P1-04）───────────────────────────────

def test_the_session_page_shows_the_policy_counts_and_what_is_still_arriving(floor, staff, monkeypatch):  # noqa: F811
    monkeypatch.setattr(watcher, "_receiving", {"a.jpg", "b.jpg", floor.shot})
    shown = _shown(staff)
    assert shown["receiving"] == 2 and shown["intake"]["id"] == floor.id and not shown["intake"]["unlimited"]
    (current,) = shown["sessions"]
    assert (current["name"], current["state"], current["receiving"], current["counts"]["active"]) == ("上半場", "open", True, 1)
    assert current["until"] == current["ends_at"] + current["grace"]
    text = json.dumps(shown)
    assert not any(code in text for code in floor.codes.values()) and "request" not in text
    grants = pickup_access._data.grants
    assert not any(grant_id in text for grant_id in grants)
    photos = {photo["filename"]: photo for photo in staff.get("/api/admin/incoming").json()["photos"]}
    assert photos[floor.shot]["pickup_session"] == floor.id and photos[floor.shot]["pickup_until"] == current["until"]
    assert photos[floor.shot]["received_at"] == int(floor.shot[:13]) // 1000


def test_uploads_after_the_deadline_say_they_are_late(floor):
    floor.time.go(3 * HOUR)
    uploaded = _upload(floor.admin)
    assert uploaded["pickup"] == "held" and uploaded["pickup_late"] and uploaded["pickup_token"] is None
    assert _shown(floor.admin)["sessions"][0]["counts"]["late"] == 1


def test_files_being_received_are_counted_until_they_are_done(tmp_path, monkeypatch):
    counted = []

    async def stable(_path):
        counted.append(watcher.receiving())
        return True

    async def on_photo(_name):
        counted.append(watcher.receiving())
        raise OSError("processing failed")

    monkeypatch.setattr(watcher, "_wait_for_stable_file", stable)
    asyncio.run(watcher.PhotoHandler(on_photo, None)._process_when_stable(tmp_path / "a.jpg"))
    assert counted == [{"a.jpg"}, {"a.jpg"}] and not watcher.receiving()


# ── 日誌與操作紀錄（A24）─────────────────────────────────────

def test_logs_and_audit_hold_no_codes_or_records(floor, caplog):
    caplog.set_level("DEBUG")
    client = floor.admin
    grant(client.cookies["pb_session"], step_up.EXTEND)
    for name in ("limit longer", "extend", "move tighter", "create", "unlimited", "shorten"):
        assert _send(client, floor, name, **_proof(client)).status_code == 200, name
    assert _send(client, floor, "revoke", **_proof(client)).status_code == 200
    new = post(client, f"{PICKUP}/reissue", **_target(floor.shot)[0], terms={"unlimited": True}, **_proof(client)).json()["code"]
    floor.time.go(9 * HOUR)
    floor.time.adjust(-2 * HOUR)
    post(client, f"{PICKUP}/clock", **_shown(client)["clock"], **_proof(client))
    audit = json.dumps(client.get(config.API_ADMIN_AUDIT_ROUTE, params={"limit": 50}).json(), ensure_ascii=False)
    for expected in ("上半場", "下半場", "建立限時場次", "整場停用取件", "確認主機時間", "移動照片的場次", "指定單張取件期限"):
        assert expected in audit, expected
    private = [new, *floor.codes.values(), *pickup_access._data.grants, *pickup_access._data.photos, *pickup_access._ledger.entries,
               pickup_access._ledger.encoded_key(), ADMIN]
    assert not [value for value in private if value in audit + caplog.text]




def test_revoking_a_session_includes_photos_that_arrive_before_the_write(floor, monkeypatch):
    """確認之後、執行之前又收到照片：包含在內，張數如實記錄；之後到達的不會自動開放，每次停用都要重新驗證。"""
    body, real, codes = {"session_id": floor.id, "version": session(floor.id)["version"]}, pickup_sessions.revoke, []

    def revoke(*args):
        codes.append(floor.take(name_of(8)))
        return real(*args)

    before = _shown(floor.admin)["sessions"][0]["counts"]["total"]
    monkeypatch.setattr(pickup_sessions, "revoke", revoke)
    grant(floor.admin.cookies["pb_session"], step_up.EXTEND)  # 其他操作的 10 分鐘再次驗證不算數
    assert post(floor.admin, f"{PICKUP}/sessions/revoke", **body, password=ADMIN).json()["reason"] == "step_up_required" and not codes
    response = post(floor.admin, f"{PICKUP}/sessions/revoke", **body, **_proof(floor.admin))
    assert response.json() == {"revoked": before + 1}
    shown = _shown(floor.admin)["sessions"][0]
    assert (shown["id"], shown["state"], shown["counts"]["revoked"]) == (floor.id, "revoked", before + 1)
    entry = floor.admin.get(config.API_ADMIN_AUDIT_ROUTE, params={"limit": 1}).json()["entries"][0]
    assert entry["detail"]["count"] == before + 1
    later = floor.take(name_of(9))
    assert floor.record(name_of(9))["state"] == "held" and not floor.usable(codes[0]) and not floor.usable(later)


def test_photos_that_arrive_right_before_the_write_are_asked_about_again(floor, monkeypatch):
    """檢查之後、執行之前又收到照片：回應和第一次相同，畫面才能再問一次。"""
    body = {"session_id": floor.id, "version": session(floor.id)["version"], "ends_at": int(time.time()), "grace_hours": 0}
    first = post(floor.admin, f"{PICKUP}/sessions/change", **body)
    real = pickup_sessions.change

    def change(*args):
        floor.take(name_of(8))
        return real(*args)

    monkeypatch.setattr(pickup_sessions, "change", change)
    second = post(floor.admin, f"{PICKUP}/sessions/change", **body, confirm_expire=first.headers["x-pickup-expiring"])
    assert [(item.status_code, item.headers["x-pickup-reason"]) for item in (first, second)] == [(409, "would-expire")] * 2
    assert second.headers["x-pickup-expiring"] != first.headers["x-pickup-expiring"]
