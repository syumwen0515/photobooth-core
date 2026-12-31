"""所有路由的安全分類：沒有登記、換了處理函式或沒有接上再次驗證的路由一律拒絕。"""
import re
from pathlib import Path

import pytest
from fastapi import APIRouter, Depends, FastAPI, WebSocket
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import app_state, auth, config, main, route_security, step_up
from app.route_security import (
    ADMIN, DEPENDS, EVERY, FIELDS, MOUNT, NONE, PRE_LOGIN, PUBLIC, ROUTES, SCOPED, SESSION, WEBSOCKET, Rule, methods_of, needs_csrf,
)
from app.runtime_settings import ACCESS, OPERATIONS, PROTECTION
from mfa_helpers import operator_session

ADMIN_API = Path(__file__).resolve().parents[2] / "docs" / "admin-api.md"
HTTP = [key for key in ROUTES if key[0] not in (WEBSOCKET, MOUNT)]


def _url(path):
    return re.sub(r"\{[^}]+\}", "x", path)


def _client(username=None):
    client = TestClient(main.app, raise_server_exceptions=False)
    if username:
        client.cookies.set(config.SESSION_COOKIE_NAME, auth.create_session(username))
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    return client


@pytest.fixture(autouse=True)
def _no_sessions():
    yield
    auth._sessions.clear()


# ── 分類完整 ──

def test_every_route_is_classified_and_no_entry_is_stale():
    """新增路由而沒有在 route_security.ROUTES 分類時，這個測試必須失敗。"""
    assert route_security.problems(main.app.router.routes) == []
    assert {(method, route.path) for route in main.app.router.routes for method in methods_of(route)} == set(ROUTES)


def test_no_two_routes_share_a_method_and_path():
    """重複登記時只有第一個會執行，分類表卻看不出來。"""
    keys = [(method, route.path) for route in main.app.router.routes for method in methods_of(route)]
    assert len(keys) == len(set(keys))


def test_the_document_lists_every_non_public_route():
    text = ADMIN_API.read_text(encoding="utf-8")
    assert route_security.table() in text, "請以 python -m app.route_security 重新產生 docs/admin-api.md 的清單"


def test_required_high_risk_operations_keep_their_class():
    """核定的分類寫死在這裡：改動 ROUTES 不會不小心降低任何一項。"""
    every = {(method, path.removeprefix("/api/admin/")) for (method, path), rule in ROUTES.items() if rule.check == EVERY}
    assert every == {
        ("POST", "backup"), ("POST", "backup/{job_id}/download"), ("POST", "backup/{job_id}/key"),
        ("POST", "restore/{pending_id}/confirm"), ("POST", "restore/previous/{name}/delete"), ("POST", "reset"),
        ("DELETE", "incoming"), ("POST", "incoming/delete"), ("PUT", "accounts/password"), ("PUT", "ngrok/traffic-policy"), ("POST", "step-up"),
        ("POST", "tunnel/event-mode"), ("POST", "tunnel/exception-start"), ("POST", "tunnel/leftovers/dismiss"),
        ("POST", "pickup/open"), ("POST", "pickup/upgrade"), ("POST", "pickup/intake"), ("POST", "pickup/replacement"), ("POST", "pickup/revoke-selected"),
        ("POST", "pickup/sessions/revoke"), ("POST", "pickup/clock"),
        ("POST", "mfa/enroll"), ("POST", "mfa/disable"), ("POST", "mfa/reset"), ("POST", "mfa/recovery-codes"),
    }
    scoped = {scope: {(method, path.removeprefix("/api/admin/")) for (method, path), rule in ROUTES.items()
                      if rule.check == SCOPED and rule.scope == scope} for scope in (step_up.ACCOUNTS, step_up.CONNECTIONS)}
    assert scoped == {
        step_up.ACCOUNTS: {("POST", "accounts"), ("DELETE", "accounts")},
        step_up.CONNECTIONS: {
            ("POST", "ngrok/domain"), ("POST", "ngrok/token"), ("DELETE", "ngrok/config"), ("POST", "cloudflare/config"),
            ("DELETE", "cloudflare/config"), ("POST", "cloudflare/install"), ("POST", "line/config"), ("DELETE", "line/config"),
            ("POST", "ngrok/start"), ("POST", "cloudflare/start"),
        },
    }
    assert [path for (_, path), rule in ROUTES.items() if rule.check == FIELDS] == [config.API_ADMIN_SYSTEM_SETTINGS_ROUTE]
    depends = {(method, path.removeprefix("/api/admin/")) for (method, path), rule in ROUTES.items() if rule.check == DEPENDS}
    assert depends == {("DELETE", "backup/{job_id}"), ("POST", "gallery-settings"), ("POST", "pickup/reissue"),
                       ("POST", "pickup/sessions"), ("POST", "pickup/sessions/change"), ("POST", "pickup/move"), ("POST", "pickup/limit")}
    only_admin = {("DELETE", "incoming"), ("POST", "ngrok/start"), ("POST", "cloudflare/start"), ("DELETE", "backup/{job_id}"),
                  ("POST", "backup/{job_id}/download"), ("GET", "backup/{job_id}/download"),
                  ("POST", "tunnel/event-mode"), ("DELETE", "tunnel/event-mode"), ("POST", "tunnel/policy-notice"),
                  ("POST", "tunnel/exception-start"), ("POST", "tunnel/leftovers/dismiss"),
                  ("POST", "pickup/open"), ("POST", "pickup/upgrade"), ("POST", "pickup/intake"), ("POST", "pickup/replacement"),
                  ("POST", "pickup/revoke-selected"), ("POST", "pickup/reissue"), ("POST", "pickup/sessions"), ("POST", "pickup/sessions/change"),
                  ("POST", "pickup/sessions/revoke"), ("POST", "pickup/move"), ("POST", "pickup/limit"), ("POST", "pickup/clock")}
    assert {ROUTES[method, f"/api/admin/{path}"].access for method, path in only_admin} == {ADMIN}


def test_every_system_setting_has_a_class():
    guards = {spec["key"]: spec.get("guard") for spec in config.SYSTEM_SETTING_SPECS}
    assert set(guards.values()) == {ACCESS, PROTECTION, OPERATIONS}
    assert {key for key, guard in guards.items() if guard == ACCESS} == {
        "admin_allowed_networks", "csrf_trusted_origins", "cors_origins"}
    assert "login_rate_limit" in {key for key, guard in guards.items() if guard == PROTECTION}
    assert app_state.runtime_settings.guard("not-a-setting") == ACCESS  # 不認得的當作最嚴格


# ── 沒有分類就拒絕 ──

@pytest.fixture
def extra():
    """暫時加入正式服務的路由，測試後移除。"""
    before = list(main.app.router.routes)
    router = APIRouter()
    router.ran = []

    def add():
        main.app.router.routes.extend(router.routes)  # 與 main.py 相同的加入方式
        return router.ran
    router.add = add
    yield router
    main.app.router.routes[:] = before


@pytest.mark.parametrize("path", ["/api/admin/new-feature", "/api/new-feature", "/anything", "/api/auth/new"])
@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_unregistered_route_is_refused_even_for_admin(extra, method, path, caplog):
    @extra.api_route(path, methods=[method])
    async def new_feature():
        extra.ran.append(1)

    ran = extra.add()
    refused = _client("admin").request(method, path)
    assert refused.status_code == 403 and "沒有登記安全分類" in refused.json()["detail"]
    assert ran == [] and "已拒絕" in caplog.text
    assert route_security.problems(main.app.router.routes) == [f"{method} {path}：沒有登記安全分類"]


def test_a_router_included_another_way_is_refused_too(extra):
    """新版 FastAPI 的 include_router() 包成一整塊，看不到裡面的路由：一樣拒絕。"""
    @extra.get("/api/admin/new-feature")
    async def new_feature():
        extra.ran.append(1)

    main.app.include_router(extra)
    assert _client("admin").get("/api/admin/new-feature").status_code == 403 and extra.ran == []
    assert route_security.problems(main.app.router.routes) != []


def test_another_method_on_a_registered_path_needs_its_own_entry(extra):
    @extra.patch("/api/admin/accounts")
    async def rename():
        extra.ran.append(1)

    ran = extra.add()
    client = _client("admin")
    assert client.patch("/api/admin/accounts").status_code == 403 and ran == []
    assert client.get("/api/admin/accounts").status_code == 200


def test_unregistered_websocket_and_folder_are_refused(extra, tmp_path):
    (tmp_path / "a.txt").write_text("private")

    @extra.websocket("/ws/new")
    async def new_socket(websocket: WebSocket):
        extra.ran.append(1)
        await websocket.accept()

    ran = extra.add()
    main.app.mount("/files", StaticFiles(directory=tmp_path), name="files")
    client = _client("admin")
    with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect("/ws/new"):
        pass
    assert closed.value.code == 1008 and ran == []
    response = client.get("/files/a.txt")
    assert response.status_code == 403 and "private" not in response.text


def _entry(monkeypatch, rule, path="/api/admin/new", method="POST"):
    monkeypatch.setitem(ROUTES, (method, path), rule)


def test_registered_route_without_its_step_up_is_refused(extra, monkeypatch):
    """登記為需要再次驗證，卻忘了接上：不能以只需要登入的方式執行。"""
    @extra.post("/api/admin/new")
    async def new():
        extra.ran.append(1)

    ran, client = extra.add(), _client("admin")
    handler = f"{new.__module__}.{new.__qualname__}"
    for check, scope in ((EVERY, ""), (DEPENDS, ""), (FIELDS, step_up.CONNECTIONS), (SCOPED, step_up.ACCOUNTS)):
        _entry(monkeypatch, Rule(ADMIN, handler, "新功能", check, scope))
        assert client.post("/api/admin/new").status_code == 403 and ran == [], check
    _entry(monkeypatch, Rule(ADMIN, handler, "新功能"))
    assert client.post("/api/admin/new").status_code == 200 and ran == [1]  # 分類正確才會執行


def test_step_up_of_another_scope_does_not_count(extra, monkeypatch):
    @extra.post("/api/admin/new", dependencies=[Depends(step_up.within(step_up.CONNECTIONS))])
    async def new():
        extra.ran.append(1)

    ran = extra.add()
    _entry(monkeypatch, Rule(ADMIN, f"{new.__module__}.{new.__qualname__}", "新功能", SCOPED, step_up.ACCOUNTS))
    client = _client()
    client.cookies.set(config.SESSION_COOKIE_NAME, operator_session())
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    assert client.post("/api/admin/new").status_code == 403 and ran == []


def test_a_different_handler_behind_a_known_path_is_refused(monkeypatch):
    key = ("GET", "/api/admin/accounts")
    monkeypatch.setitem(ROUTES, key, ROUTES[key]._replace(handler="accounts.something_else"))
    assert _client("admin").get("/api/admin/accounts").status_code == 403


def test_protected_route_outside_the_csrf_area_is_refused(extra, monkeypatch):
    @extra.post("/elsewhere")
    async def new():
        extra.ran.append(1)

    ran = extra.add()
    _entry(monkeypatch, Rule(SESSION, f"{new.__module__}.{new.__qualname__}", "新功能"), "/elsewhere")
    assert _client("admin").post("/elsewhere").status_code == 403 and ran == []


def test_an_app_without_classification_would_have_run_it():
    """對照：同樣的路由在沒有這層檢查的服務上會執行，所以上面的 403 來自分類檢查。"""
    app = FastAPI()
    app.post("/api/admin/new")(lambda: "ran")
    assert TestClient(app).post("/api/admin/new").json() == "ran"


# ── 逐一檢查每個路由 ──

@pytest.mark.parametrize("method, path", [key for key in HTTP if ROUTES[key].access in (SESSION, ADMIN)])
def test_every_protected_route_needs_a_login(method, path):
    response = _client().request(method, _url(path), follow_redirects=False)
    if ROUTES[method, path].own_login_check:
        assert response.status_code in (302, 303, 307) and "/login" in response.headers["location"]
    else:
        assert response.status_code == 401, response.text


@pytest.mark.parametrize("method, path", [key for key in HTTP if ROUTES[key].access == ADMIN])
def test_every_admin_route_refuses_sub_accounts(method, path):
    """直接呼叫 API，不經過畫面；內容正確與否都一樣。"""
    client = _client("staff")
    for body in (None, {"password": "x", "code": "123456", "role": "admin", "is_admin": True, "verified": True}):
        response = client.request(method, _url(path), json=body)
        assert response.status_code == 403 and "僅 admin 可" in response.json()["detail"], response.text


@pytest.mark.parametrize("method, path", [key for key in HTTP if needs_csrf(key[0], ROUTES[key])])
def test_every_change_needs_a_csrf_token(method, path):
    client = _client("admin")
    del client.headers["X-CSRF-Token"]
    response = client.request(method, _url(path))
    assert response.status_code == 403 and "CSRF" in response.text.upper(), response.text


def test_public_and_login_routes_stay_reachable():
    client = _client()
    for (method, path), rule in ROUTES.items():
        if rule.access in (PUBLIC, PRE_LOGIN) and method == "GET":
            response = client.get(_url(path), follow_redirects=False)
            assert "沒有登記" not in response.text and "請先登入" not in response.text, path
    for path in ("/", "/app", "/pickup", "/login", f"{config.API_CUSTOMER_PREFIX}/templates", "/api/gallery", "/health/live"):
        assert client.get(path).status_code == 200, path
    assert client.post("/api/pickup", json={"code": "ZZZZZZ"}).status_code == 404
    assert client.get("/no-such-page").status_code == 404
    assert client.delete("/api/index-text").status_code == 405


def test_original_photos_and_live_updates_keep_their_own_login_check():
    client = _client()
    assert client.get("/static/incoming/a.jpg").status_code == 401
    with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(config.WS_PHOTO_ROUTE) as socket:
        socket.receive_text()
    assert closed.value.code == 1008


def test_classification_values_are_known():
    for key, rule in ROUTES.items():
        assert rule.access in (PUBLIC, PRE_LOGIN, SESSION, ADMIN) and rule.name, key
        assert rule.check in (NONE, EVERY, SCOPED, FIELDS, DEPENDS, route_security.TICKET), key
        assert bool(rule.scope) == (rule.check in (SCOPED, FIELDS)), key
        assert bool(rule.when) == (rule.check == DEPENDS), key
        assert rule.access != PUBLIC or rule.check == NONE, key
