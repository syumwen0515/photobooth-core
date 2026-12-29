"""取件授權的公開入口與後台 API：所有入口的判斷一致、失敗時看不出原因，以及 admin 的三種確認。"""
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import app_state, config, connection_settings, line_bot, main, pickup_access, pickup_codes, site_settings
from mfa_helpers import fresh_totp, post
from pickup_helpers import name_of, shop  # noqa: F401 — fixture 由 pytest 依名稱取用
from test_line_bot import FakeLine, SECRET, webhook
from test_mfa_login import ADMIN, STAFF, accounts, admin, staff  # noqa: F401

PICKUP = config.API_ADMIN_PICKUP_ROUTE
NAMES = ("active", "held", "revoked", "expired", "changed", "missing")


@pytest.fixture
def desk(shop, admin, monkeypatch):  # noqa: F811
    """每一種狀態各有一張真的照片，LINE 也已設定。"""
    shop.restart()
    shop.codes = {state: shop.take(name_of(index), _jpeg()) for index, state in enumerate(NAMES)}
    shop.names = {state: name_of(index) for index, state in enumerate(NAMES)}
    data = pickup_access._data.copy()
    data.change_grant(data.current(shop.names["held"])[1], state="held", reason="restored")
    data.change_grant(data.current(shop.names["revoked"])[1], state="revoked")
    data.change_grant(data.current(shop.names["expired"])[1], until=1)
    pickup_access._save_tighter(data, [], [shop.names[state] for state in ("held", "revoked", "expired")])
    shop.overwrite(shop.names["changed"], _jpeg("red"))
    shop.check()
    (config.INCOMING_DIR / shop.names["missing"]).unlink()
    shop.admin = admin
    monkeypatch.setattr(connection_settings, "get_public_base_url", lambda: "https://photo.example.com")
    shop.line = FakeLine()
    monkeypatch.setattr(line_bot, "MessagingApi", shop.line)
    line_bot._user_attempts.clear()
    connection_settings.init_line_bot({"channel_secret": SECRET, "channel_access_token": "token"})
    _forget_attempts()
    yield shop
    _forget_attempts()
    line_bot._user_attempts.clear()
    line_bot.reset()


def _forget_attempts():
    pickup_codes._pickup_fail_log.clear()
    pickup_codes._pickup_blocked_until.clear()


def _jpeg(color="teal"):
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, "JPEG")
    return buffer.getvalue()


def _public(code):
    """同一個碼從每個公開入口得到的結果。"""
    client = TestClient(main.app, headers={"ngrok-skip-browser-warning": "1"})
    token = client.get("/api/auth/csrf").json()["token"]
    return {
        "輸入取件碼": client.post("/api/pickup", json={"code": code}, headers={"X-CSRF-Token": token}),
        "取件頁": client.get(f"/download/{code}"),
        "下載": client.get(f"/api/photo/{code}"),
    }


def _line(shop, code):  # noqa: F811
    shop.line.replies.clear()
    assert webhook(code).status_code == 200
    return shop.line.replies[-1]


def _confirm(client, path, password=ADMIN, code=None, **body):
    return post(client, f"{PICKUP}/{path}", password=password, code=code or fresh_totp("admin", client.secret), **body)


# ── 公開入口 ───────────────────────────────────────────────

def test_every_entrance_agrees_and_never_says_why(desk):
    allowed = _public(desk.codes["active"])
    assert {response.status_code for response in allowed.values()} == {200}
    assert desk.codes["active"] in _line(desk, desk.codes["active"])
    unknown = "NQSUCH"
    expected = {name: (404, response.text.replace(unknown, "?")) for name, response in _public(unknown).items()}
    line = _line(desk, unknown)
    for state in NAMES[1:]:
        _forget_attempts()
        code = desk.codes[state]
        found = {name: (response.status_code, response.text.replace(code, "?")) for name, response in _public(code).items()}
        for name in found:
            assert found[name][0] == 404, (state, name)
            if name != "取件頁":  # 頁面每次有不同的 nonce
                assert found[name] == expected[name], (state, name)
        assert _line(desk, code) == line, state


def test_paused_and_unknown_codes_count_the_same(desk):
    limit = app_state.setting("pickup_fail_limit")
    for code in (desk.codes["held"], "NQSUCH"):
        _forget_attempts()
        client = TestClient(main.app)
        statuses = [client.get(f"/api/photo/{code}").status_code for _ in range(limit + 1)]
        assert statuses == [404] * limit + [429]


def test_unreadable_records_answer_503_everywhere_without_counting(desk, monkeypatch):
    monkeypatch.setattr(pickup_access, "_problem", "Permission denied")
    for code in (desk.codes["active"], "NQSUCH"):
        for name, response in _public(code).items():
            assert response.status_code == 503 and "Permission" not in response.text, name
        assert "https://" not in _line(desk, code)
    assert not pickup_codes._pickup_fail_log
    page = _public("NQSUCH")["取件頁"].text
    assert 'data-notice="unavailable"' in page


def test_customer_selfie_is_refused_before_composing_when_it_could_not_be_collected(desk, monkeypatch):
    monkeypatch.setattr(site_settings, "load_selfie_config", lambda: {"enabled": True})
    monkeypatch.setattr(pickup_access, "intake_open", lambda: False)
    client = TestClient(main.app)
    token = client.get("/api/auth/csrf").json()["token"]
    refused = client.post(f"{config.API_CUSTOMER_PREFIX}/composite", headers={"X-CSRF-Token": token}, files={"file": ("a.jpg", b"x", "image/jpeg")})
    assert refused.status_code == 503 and refused.json()["pickup"] is True


# ── 後台 ───────────────────────────────────────────────────

def test_status_is_for_signed_in_users_and_holds_no_code(desk, staff):  # noqa: F811
    assert TestClient(main.app).get(f"{PICKUP}/status").status_code == 401
    for client in (desk.admin, staff):
        response = client.get(f"{PICKUP}/status")
        body = response.json()
        assert response.status_code == 200 and (body["held"], body["openable"], body["changed"]) == (1, 1, 1)
        assert not any(code in response.text for code in desk.codes.values())
        assert not any(value in response.text for value in (*pickup_access._data.photos, *pickup_access._data.grants))


def test_photo_list_shows_the_state_and_keeps_the_code_searchable(desk):
    listed = {photo["filename"]: photo for photo in desk.admin.get("/api/admin/incoming").json()["photos"]}
    states = {state: listed[desk.names[state]]["pickup"] for state in NAMES[:5]}
    assert states == {state: state for state in NAMES[:5]}
    assert listed[desk.names["held"]]["code"] == desk.codes["held"]
    found = desk.admin.get("/api/admin/incoming", params={"q": desk.codes["held"]}).json()["photos"]
    assert [photo["filename"] for photo in found] == [desk.names["held"]]


@pytest.mark.parametrize("path, body", [
    ("open", {"expected": 1}), ("intake", {"policy": "unlimited"}),
    ("replacement", {"filename": name_of(4), "revision": "1-1", "same": True}),
])
def test_staff_cannot_confirm_anything(desk, staff, path, body):  # noqa: F811
    before = desk.access()
    refused = _confirm(staff, path, password=STAFF, code=fresh_totp("staff", staff.secret), **body)
    assert refused.status_code == 403 and desk.access() == before


def test_opening_needs_a_fresh_code_and_opens_only_the_paused_photo(desk):
    for proof in ({"code": "000"}, {"password": "wrong"}):
        assert _confirm(desk.admin, "open", expected=1, **proof).status_code == 403
    assert not desk.usable(desk.codes["held"])
    code = fresh_totp("admin", desk.admin.secret)
    opened = _confirm(desk.admin, "open", expected=1, code=code)
    assert opened.status_code == 200 and opened.json() == {"opened": 1}
    assert _public(desk.codes["held"])["下載"].status_code == 200 and desk.codes["held"] in _line(desk, desk.codes["held"])
    for state in ("revoked", "expired", "changed"):
        _forget_attempts()
        assert _public(desk.codes[state])["下載"].status_code == 404
    desk.restart()
    assert desk.usable(desk.codes["held"])


def test_opening_something_else_than_what_was_shown_is_refused_and_keeps_the_code(desk):
    code = fresh_totp("admin", desk.admin.secret)
    for body in ({"expected": 2}, {"expected": 1, "filenames": [desk.names["revoked"]]},
                 {"expected": 1, "filenames": [desk.names["changed"]]}):
        assert _confirm(desk.admin, "open", code=code, **body).status_code == 409
    assert _confirm(desk.admin, "open", expected=1, code=code).status_code == 200  # 驗證碼還沒用掉


@pytest.mark.parametrize("flag", ["maintenance_active", "reset_active"])
def test_nothing_is_opened_during_a_restore_or_reset(desk, monkeypatch, flag):
    token, code = desk.admin.get("/api/auth/csrf").json()["token"], fresh_totp("admin", desk.admin.secret)
    monkeypatch.setattr(app_state, flag, True)
    refused = desk.admin.post(f"{PICKUP}/open", json={"password": ADMIN, "code": code, "expected": 1}, headers={"X-CSRF-Token": token})
    assert refused.status_code in (409, 503), refused.text
    monkeypatch.setattr(app_state, flag, False)
    assert not desk.usable(desk.codes["held"])


def test_disk_failure_is_reported_and_opens_nothing(desk, monkeypatch):
    def refuse(_data):
        raise OSError(28, "No space left on device", str(config.PICKUP_ACCESS_FILE))

    monkeypatch.setattr(pickup_access, "_write_access", refuse)
    failed = _confirm(desk.admin, "open", expected=1)
    assert failed.status_code == 500 and str(config.STORAGE_DIR) not in failed.text and not desk.usable(desk.codes["held"])


@pytest.mark.parametrize("same", [True, False])
def test_confirming_a_replaced_photo(desk, same):
    name, code = desk.names["changed"], desk.codes["changed"]
    (shown,) = desk.admin.get(f"{PICKUP}/status").json()["changed_files"]
    done = _confirm(desk.admin, "replacement", filename=name, revision=shown["revision"], same=same)
    assert done.status_code == 200, done.text
    assert desk.usable(code) is same
    current = desk.record(name)["code"]
    assert (current == code) is same and desk.usable(current) and current not in done.text
    again = _confirm(desk.admin, "replacement", filename=name, revision=shown["revision"], same=same)
    assert again.status_code == 409


def test_setting_the_intake_policy_only_when_it_is_unknown(desk):
    assert _confirm(desk.admin, "intake", policy="unlimited").status_code == 409
    (desk.private / config.PICKUP_GUARD_FILE_NAME).unlink()
    desk.restart()
    uploaded = _upload(desk.admin)
    assert uploaded["pickup"] == "held" and (config.INCOMING_DIR / uploaded["filename"]).is_file()
    assert _confirm(desk.admin, "intake", policy="unlimited").status_code == 200
    assert _upload(desk.admin)["pickup"] == "active" and not desk.usable(uploaded["code"])


def _upload(client):
    token = client.get("/api/auth/csrf").json()["token"]
    response = client.post("/api/admin/upload-incoming", files={"file": ("a.jpg", _jpeg("blue"), "image/jpeg")}, headers={"X-CSRF-Token": token})
    assert response.status_code == 200, response.text
    return response.json()


def test_audit_log_and_service_log_hold_no_code(desk, caplog):
    caplog.set_level("DEBUG")
    _confirm(desk.admin, "open", expected=1)
    (shown,) = pickup_access.status()["changed_files"]
    _confirm(desk.admin, "replacement", filename=shown["filename"], revision=shown["revision"], same=False)
    new = desk.record(shown["filename"])["code"]
    entries = desk.admin.get(config.API_ADMIN_AUDIT_ROUTE, params={"limit": 50})
    audit = json.dumps(entries.json(), ensure_ascii=False)
    assert "開放暫停中的取件" in audit or f"{PICKUP}/open" in audit
    assert not any(code in audit + caplog.text for code in (*desk.codes.values(), new))
