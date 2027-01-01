"""取件授權的公開入口與後台 API：所有入口的判斷一致、失敗時看不出原因，以及 admin 的三種確認。"""
import io
import json
import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import app_state, config, connection_settings, line_bot, log_store, main, photo_metadata, pickup_access, pickup_codes, site_settings, storage_jobs, thumbnails
from app.routes import pickup_admin
from mfa_helpers import fresh_totp, post
from pickup_helpers import name_of, open_shown, shop  # noqa: F401 — fixture 由 pytest 依名稱取用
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


def _open_replacement(desk, name):
    """這台主機用過期限：確認成另一張照片之後先暫停，admin 指定期限才開放。"""
    assert not desk.usable(desk.record(name)["code"]) and pickup_access.photo_state(name)["pickup_needs_terms"]
    assert open_shown([name]) == 1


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


def _shown(name=None):
    """畫面上看到的 token：單張卡片，或全部。"""
    return pickup_access.photo_state(name)["pickup_token"] if name else pickup_access.status()["open_token"]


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
    ("open", {"token": "x"}), ("intake", {"policy": "unlimited", "version": "x"}),
    ("replacement", {"filename": name_of(4), "revision": "1-1-1", "same": True}),
])
def test_staff_cannot_confirm_anything(desk, staff, path, body):  # noqa: F811
    before = desk.access()
    refused = _confirm(staff, path, password=STAFF, code=fresh_totp("staff", staff.secret), **body)
    assert refused.status_code == 403 and desk.access() == before


def test_opening_needs_a_fresh_code_and_opens_only_the_paused_photo(desk):
    for proof in ({"code": "000"}, {"password": "wrong"}):
        assert _confirm(desk.admin, "open", token=_shown(), **proof).status_code == 403
    assert not desk.usable(desk.codes["held"])
    code = fresh_totp("admin", desk.admin.secret)
    opened = _confirm(desk.admin, "open", token=_shown(), code=code)
    assert opened.status_code == 200 and opened.json() == {"opened": 1}
    assert _public(desk.codes["held"])["下載"].status_code == 200 and desk.codes["held"] in _line(desk, desk.codes["held"])
    for state in ("revoked", "expired", "changed"):
        _forget_attempts()
        assert _public(desk.codes[state])["下載"].status_code == 404
    desk.restart()
    assert desk.usable(desk.codes["held"])


def test_opening_something_else_than_what_was_shown_is_refused_and_keeps_the_code(desk):
    code = fresh_totp("admin", desk.admin.secret)
    for body in ({"token": "older"}, {"token": _shown(), "filenames": [desk.names["revoked"]]},
                 {"token": _shown(), "filenames": [desk.names["changed"]]}):
        assert _confirm(desk.admin, "open", code=code, **body).status_code == 409
    assert _confirm(desk.admin, "open", token=_shown(), code=code).status_code == 200  # 驗證碼還沒用掉


def test_another_photo_that_was_paused_meanwhile_is_not_opened(desk):
    """張數相同但不是同一張：admin 看過的那張已經刪除，另一張剛好也暫停了。"""
    seen = _shown()
    pickup_codes.forget_codes([desk.names["held"]])
    data = pickup_access._data.copy()
    data.hold(data.current(desk.names["active"])[1], "restored")
    pickup_access._save_tighter(data, [], [desk.names["active"]])
    assert pickup_access.status()["openable"] == 1
    assert _confirm(desk.admin, "open", token=seen).status_code == 409 and not desk.usable(desk.codes["active"])


@pytest.mark.parametrize("when", ["planning", "sending", "thumbnail"])
def test_photo_replaced_while_it_is_being_sent_never_reaches_the_guest(desk, monkeypatch, when):
    """查到之後、讀完之前被換掉：不能送出另一位客人的照片。"""
    name, code, other = desk.names["active"], desk.codes["active"], _jpeg("red")

    def swap(*_args):
        desk.overwrite(name, other)

    if when == "thumbnail":
        real = thumbnails.generate_thumbnail
        monkeypatch.setattr(thumbnails, "generate_thumbnail", lambda *args: (swap(), real(*args)))
    else:
        real = photo_metadata.plan_clean_photo
        monkeypatch.setattr(photo_metadata, "plan_clean_photo", lambda path: (swap(), real(path))[1] if when == "planning" else real(path))
    if when == "sending":
        real_iter = photo_metadata.CleanedPhoto.iter_bytes
        monkeypatch.setattr(photo_metadata.CleanedPhoto, "iter_bytes", lambda self, *args: (swap(), real_iter(self, *args))[1])
        with pytest.raises(OSError):
            TestClient(main.app).get(f"/api/photo/{code}")
        return
    response = TestClient(main.app).get(f"/api/photo/{code}{'/thumb' if when == 'thumbnail' else ''}")
    assert response.status_code == 404 and response.json()["detail"] == config.PICKUP_NOT_FOUND_DETAIL
    assert not list(config.THUMB_DIR.glob(f"{name}*"))


def test_download_stops_when_the_photo_was_confirmed_as_another_guests(desk, monkeypatch):
    """傳送途中檔案被換掉，admin 又立刻確認成另一張照片：檔案本身已經正常，但不屬於這個取件碼。"""
    name, code = desk.names["active"], desk.codes["active"]

    def swap_and_confirm():
        desk.overwrite(name, _jpeg("red"))
        desk.check()
        pickup_codes.replace_changed(name, pickup_access.revision(name))
        _open_replacement(desk, name)

    real_iter = photo_metadata.CleanedPhoto.iter_bytes
    monkeypatch.setattr(photo_metadata.CleanedPhoto, "iter_bytes", lambda self, *args: (swap_and_confirm(), real_iter(self, *args))[1])
    with pytest.raises(OSError):
        TestClient(main.app).get(f"/api/photo/{code}")
    assert desk.usable(desk.record(name)["code"]) and not desk.usable(code)


def _thumb(desk, code):
    return TestClient(main.app).get(f"/api/photo/{code}/thumb")


def _color(content):
    red, _, blue = Image.open(io.BytesIO(content)).convert("RGB").getpixel((20, 20))
    return "red" if red > blue else "teal"


@pytest.mark.parametrize("keep_time", [True, False])
def test_thumbnail_made_while_the_file_was_replaced_is_not_reused(desk, keep_time):
    """照片 A 被換成 B，後台產生了 B 的縮圖，之後又換回 A：A 的客人不可看到 B。"""
    name, code = desk.names["active"], desk.codes["active"]
    path = config.INCOMING_DIR / name
    original, info = path.read_bytes(), path.stat()
    desk.overwrite(name, _jpeg("red"))
    shown = desk.admin.get(f"{config.API_ADMIN_PREFIX}/incoming/thumb/{name}")
    assert _color(shown.content) == "red"
    desk.overwrite(name, original)
    if keep_time:
        os.utime(path, ns=(info.st_mtime_ns, info.st_mtime_ns))
    desk.check()
    assert _color(_thumb(desk, code).content) == "teal"


def test_cached_thumbnail_is_checked_again_after_it_is_read(desk, monkeypatch):
    """縮圖已經在快取裡，讀取期間照片被確認成另一張：舊取件碼不可拿到新照片的縮圖。"""
    name, code = desk.names["active"], desk.codes["active"]
    assert _thumb(desk, code).status_code == 200
    real, done = Path.read_bytes, []

    def read(path):
        if path.parent == config.THUMB_DIR and not done:
            done.append(True)
            desk.overwrite(name, _jpeg("red"))
            desk.check()
            pickup_codes.replace_changed(name, pickup_access.revision(name))
            _open_replacement(desk, name)
            assert _thumb(desk, desk.record(name)["code"]).status_code == 200
        return real(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    assert _thumb(desk, code).status_code == 404 and done
    assert _color(_thumb(desk, desk.record(name)["code"]).content) == "red"


def test_thumbnail_is_checked_and_sent_again_every_time(desk):
    """不保存在瀏覽器，也不回 304：停用之後，帶著先前的識別也拿不到縮圖。"""
    first = _thumb(desk, desk.codes["active"])
    assert "no-store" in first.headers["cache-control"] and "etag" not in first.headers
    again = TestClient(main.app).get(f"/api/photo/{desk.codes['active']}/thumb", headers={"If-None-Match": "*"})
    assert again.status_code == 200 and again.content == first.content
    pickup_access.revoke({desk.names["active"]: pickup_access.photo_state(desk.names["active"])["pickup_version"]})
    refused = TestClient(main.app).get(f"/api/photo/{desk.codes['active']}/thumb", headers={"If-None-Match": "*"})
    assert refused.status_code == 404 and "no-store" in refused.headers["cache-control"]


def test_searching_for_a_code_is_not_written_to_the_access_log(desk):
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4", "GET", f"/api/admin/incoming?page=1&q={desk.codes['held']}&x=1", "1.1", 200), None)
    for formatter in (log_store._FileFormatter(config.LOG_FORMAT, app_state.log_redactor),
                      log_store.RedactingFormatter(None, app_state.log_redactor)):
        text = formatter.format(record)
        assert desk.codes["held"] not in text and "page=1&q=***&x=1" in text

    class Broken:
        def redact(self, _text):
            raise RuntimeError

    assert desk.codes["held"] not in log_store._FileFormatter(config.LOG_FORMAT, Broken()).format(record)


def test_confirmation_that_no_longer_applies_does_not_stop_a_backup(desk, monkeypatch):
    stopped = []
    monkeypatch.setattr(pickup_admin, "_check", lambda *_args: None)  # 送出時還有效，之後任何時候才改變
    monkeypatch.setattr(storage_jobs, "stop_confirmed_backup", stopped.append)
    revision = desk.admin.get(f"{PICKUP}/status").json()["changed_files"][0]["revision"]
    for path, body in (("open", {"token": "older"}), ("intake", {"policy": "unlimited", "version": "x"}),
                       ("replacement", {"filename": desk.names["active"], "revision": revision, "same": True})):
        assert _confirm(desk.admin, path, **body).status_code == 409 and not stopped, path
    with monkeypatch.context() as patched:  # 最後一刻才改變：真正執行時才發現
        def changed(*_args):
            raise pickup_access.ChangedError("x")

        patched.setattr(pickup_access, "open_held", changed)
        assert _confirm(desk.admin, "open", token=_shown()).status_code == 409 and not stopped
    assert _confirm(desk.admin, "open", token=_shown()).status_code == 200 and len(stopped) == 1


@pytest.mark.parametrize("flag", ["maintenance_active", "reset_active"])
def test_nothing_is_opened_during_a_restore_or_reset(desk, monkeypatch, flag):
    token, code = desk.admin.get("/api/auth/csrf").json()["token"], fresh_totp("admin", desk.admin.secret)
    monkeypatch.setattr(app_state, flag, True)
    refused = desk.admin.post(f"{PICKUP}/open", json={"password": ADMIN, "code": code, "token": _shown()}, headers={"X-CSRF-Token": token})
    assert refused.status_code in (409, 503), refused.text
    monkeypatch.setattr(app_state, flag, False)
    assert not desk.usable(desk.codes["held"])


def test_disk_failure_is_reported_and_opens_nothing(desk, monkeypatch):
    def refuse(_data):
        raise OSError(28, "No space left on device", str(config.PICKUP_ACCESS_FILE))

    monkeypatch.setattr(pickup_access, "_write_access", refuse)
    failed = _confirm(desk.admin, "open", token=_shown())
    assert failed.status_code == 500 and str(config.STORAGE_DIR) not in failed.text and not desk.usable(desk.codes["held"])


@pytest.mark.parametrize("same", [True, False])
def test_confirming_a_replaced_photo(desk, same):
    name, code = desk.names["changed"], desk.codes["changed"]
    (shown,) = desk.admin.get(f"{PICKUP}/status").json()["changed_files"]
    done = _confirm(desk.admin, "replacement", filename=name, revision=shown["revision"], same=same)
    assert done.status_code == 200, done.text
    assert desk.usable(code) is same
    current = desk.record(name)["code"]
    assert done.json()["pickup"] == ("active" if same else "held")
    if not same:
        _open_replacement(desk, name)
    assert (current == code) is same and desk.usable(current) and current not in done.text
    again = _confirm(desk.admin, "replacement", filename=name, revision=shown["revision"], same=same)
    assert again.status_code == 409


def test_setting_the_intake_policy_only_when_it_is_unknown(desk):
    assert _confirm(desk.admin, "intake", policy="unlimited", version=pickup_access.intake_version()).status_code == 409
    (desk.private / config.PICKUP_GUARD_FILE_NAME).unlink()
    desk.restart()
    uploaded = _upload(desk.admin)
    assert uploaded["pickup"] == "held" and (config.INCOMING_DIR / uploaded["filename"]).is_file()
    assert _confirm(desk.admin, "intake", policy="unlimited", version=pickup_access.intake_version()).status_code == 200
    assert _upload(desk.admin)["pickup"] == "active" and not desk.usable(uploaded["code"])


def _upload(client):
    token = client.get("/api/auth/csrf").json()["token"]
    response = client.post("/api/admin/upload-incoming", files={"file": ("a.jpg", _jpeg("blue"), "image/jpeg")}, headers={"X-CSRF-Token": token})
    assert response.status_code == 200, response.text
    return response.json()


def test_audit_log_and_service_log_hold_no_code(desk, caplog):
    caplog.set_level("DEBUG")
    _confirm(desk.admin, "open", token=_shown())
    (shown,) = pickup_access.status()["changed_files"]
    _confirm(desk.admin, "replacement", filename=shown["filename"], revision=shown["revision"], same=False)
    new = desk.record(shown["filename"])["code"]
    entries = desk.admin.get(config.API_ADMIN_AUDIT_ROUTE, params={"limit": 50})
    audit = json.dumps(entries.json(), ensure_ascii=False)
    assert "開放暫停中的取件" in audit or f"{PICKUP}/open" in audit
    assert not any(code in audit + caplog.text for code in (*desk.codes.values(), new))
