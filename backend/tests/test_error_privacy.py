"""錯誤回應不含使用者送出的內容或已設定的憑證，但仍說得出哪個欄位有什麼問題。"""
import json
from types import SimpleNamespace

import pytest
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, ValidationError, field_validator
from pydantic_core import PydanticCustomError
from starlette.exceptions import HTTPException

from app import app_state, auth, auth_errors, config, main, schemas, tunnels, web
from mfa_helpers import operator_session

SECRET = "TOP-SECRET-VALUE"
LOGIN = "/api/auth/login"
MFA = "/api/admin/mfa"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json")
    auth.add_account("admin", "admin-password-1")
    client = TestClient(main.app, raise_server_exceptions=False)
    client.cookies.set(config.SESSION_COOKIE_NAME, operator_session())
    client.headers["X-CSRF-Token"] = client.get("/api/auth/csrf").json()["token"]
    return client


def _refused(client, method, path, content, status=422, content_type="application/json"):
    if not isinstance(content, (bytes, str)):
        content = json.dumps(content)
    response = client.request(method, path, content=content, headers={"Content-Type": content_type})
    assert response.status_code == status, response.text
    assert SECRET not in response.text
    assert "no-store" in response.headers["cache-control"]
    return response.json()["detail"]


LONG = SECRET + "x" * 9000


@pytest.mark.parametrize("method, path, body, field", [
    ("POST", LOGIN, {"username": "a", "password": [SECRET]}, "password"),
    ("POST", LOGIN, {"username": {"nested": SECRET}, "password": "x"}, "username"),
    ("POST", LOGIN, {"password": SECRET}, "username"),                                          # 缺欄位時會附上整個物件
    ("POST", "/api/auth/mfa/verify", {"code": LONG}, "code"),
    ("POST", "/api/auth/mfa/verify", {"recovery_code": [SECRET]}, "recovery_code"),
    ("POST", "/api/auth/mfa/setup-code", {"code": LONG}, "code"),
    ("POST", "/api/auth/mfa/setup/confirm", {"code": {"value": SECRET}}, "code"),
    ("POST", f"{MFA}/enroll", {"password": LONG}, "password"),
    ("POST", f"{MFA}/reset", {"password": SECRET, "code": SECRET}, "username"),
    ("POST", "/api/admin/accounts", {"username": "a", "password": {"value": SECRET}}, "password"),
    ("PUT", "/api/admin/accounts/password", {"username": "a", "new_password": SECRET}, "current_password"),
    ("POST", "/api/admin/line/config", {"channel_secret": SECRET}, "channel_access_token"),
    ("POST", "/api/admin/ngrok/token", {"auth_token": [SECRET]}, "auth_token"),
    ("PUT", "/api/admin/ngrok/traffic-policy", {"yaml": [SECRET]}, "yaml"),
    ("POST", "/api/admin/cloudflare/config", {"token": LONG}, "token"),
    ("POST", "/api/admin/cloudflare/config", {"mode": SECRET}, "mode"),
    ("POST", "/api/admin/backup", {"password": "x", "include_sensitive": SECRET}, "include_sensitive"),
    ("POST", "/api/admin/reset", {"password": "x", "delete_previous": [{"name": SECRET}]}, "delete_previous"),
    ("PUT", "/api/admin/system-settings", {"values": SECRET}, "values"),
])
def test_wrong_fields_are_named_without_their_content(client, method, path, body, field):
    details = _refused(client, method, path, body)
    assert any(field in detail["loc"] for detail in details)
    assert all(set(detail) == {"type", "loc", "msg"} and detail["msg"] for detail in details)


@pytest.mark.parametrize("content, content_type", [
    (f'{{"username": "a", "password": "{SECRET}', "application/json"),      # 沒有結尾
    (f'{{"password": "{SECRET}" "username"}}', "application/json"),
    (f'"{SECRET}"', "application/json"),
    (f'["{SECRET}"]', "application/json"),
    (f"password={SECRET}", "application/x-www-form-urlencoded"),
    (f"password={SECRET}", "text/plain"),
    (b"\xff\xfe" + SECRET.encode(), "application/json"),
    ("", "application/json"),
])
def test_unreadable_bodies_are_not_repeated(client, content, content_type):
    assert _refused(client, "POST", LOGIN, content, content_type=content_type)


def test_deeply_nested_body_is_refused_quietly(client):
    response = client.post(LOGIN, content="[" * 100_000 + SECRET, headers={"Content-Type": "application/json"})
    assert response.status_code in (400, 422)  # 巢狀太深時 Python 3.13 以前回 400；3.14 能讀到壞掉的位置，回 422
    assert SECRET not in response.text and "no-store" in response.headers["cache-control"]


def test_text_that_cannot_be_encoded_is_not_repeated(client, caplog):
    response = client.post(LOGIN, content=f'{{"username": "a", "password": "\\ud800{SECRET}"}}',
                           headers={"Content-Type": "application/json"})
    assert response.status_code >= 400 and SECRET not in response.text + caplog.text


def test_names_chosen_by_the_sender_and_custom_messages_are_hidden():
    class Request:
        scope = {}

    class Body(BaseModel):
        values: dict[str, int] = Field(default_factory=dict)

    errors = [
        {"type": "int_type", "loc": ("body", "values", SECRET, 0), "msg": "Input should be a valid integer", "input": SECRET},
        {"type": "value_error", "loc": ("body", "password"), "msg": f"Value error, {SECRET}", "input": SECRET,
         "ctx": {"error": SECRET}},
    ]
    safe = auth_errors._safe_errors(Request(), RequestValidationError(errors))
    assert SECRET not in json.dumps(safe)
    assert safe[0]["loc"] == ["body", "values", "?", 0] and safe[1]["loc"] == ["body", "password"]


def test_every_request_model_rejects_a_wrong_type_without_repeating_it(client):
    """新增的路由也受保護：逐一對每個接受 JSON 的路由送出型別錯誤的內容。"""
    checked = 0
    for route in main.app.router.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None or "{" in route.path:
            continue
        models = [param.field_info.annotation for param in dependant.body_params]
        if not any(isinstance(model, type) and issubclass(model, BaseModel) for model in models):
            continue
        response = client.request(next(iter(route.methods)), route.path, json=[SECRET])
        assert response.status_code == 422 and SECRET not in response.text, route.path
        assert "no-store" in response.headers["cache-control"], route.path
        checked += 1
    assert checked >= 20


def test_configured_tokens_are_hidden_in_error_messages(client, monkeypatch):
    """ngrok 的錯誤說明會重複設定的 Token，錯誤說明會顯示在畫面上。"""
    monkeypatch.setenv("NGROK_AUTHTOKEN", SECRET)
    app_state.log_redactor.invalidate_secrets()

    def fail(*args):
        raise tunnels.TunnelError(f"ngrok 啟動失敗: Your authtoken: {SECRET}", 500)

    monkeypatch.setattr(tunnels, "start", fail)
    try:
        assert "ngrok 啟動失敗" in _refused(client, "POST", "/api/admin/ngrok/start", {}, status=500)
        monkeypatch.setattr(tunnels, "_last_error", f"Your authtoken: {SECRET}")
        assert SECRET not in client.get("/api/admin/tunnel/status").text
    finally:
        monkeypatch.undo()
        app_state.log_redactor.invalidate_secrets()


def test_unknown_message_types_are_replaced():
    """以後新增或自訂的類型：類型名稱與訊息都不顯示，不需要先知道它的名稱。"""
    class Body(BaseModel):
        code: str

        @field_validator("code")
        @classmethod
        def check(cls, value):
            raise PydanticCustomError(f"bad_{value}", "Bad code {value}", {"value": value})

    with pytest.raises(ValidationError) as failed:
        Body(code=SECRET)
    raised = [{**error, "loc": ("body", *error["loc"])} for error in failed.value.errors()]
    assert SECRET in raised[0]["msg"] and SECRET in raised[0]["type"]
    safe = auth_errors._safe_errors(SimpleNamespace(scope={}), RequestValidationError(raised))
    assert safe == [{"type": "invalid", "loc": ["body", "code"], "msg": "欄位內容不正確"}]


@pytest.mark.parametrize("detail", [
    f"token {SECRET}", [f"token {SECRET}"], {"reason": [{"text": f"token {SECRET}"}]}, {SECRET: 1},
])
def test_configured_secrets_are_hidden_anywhere_in_the_detail(client, monkeypatch, detail):
    monkeypatch.setenv("LINE_CHANNEL_SECRET", SECRET)
    app_state.log_redactor.invalidate_secrets()

    def fail(*args, **kwargs):
        raise HTTPException(status_code=400, detail=detail)

    monkeypatch.setattr(web, "require_auth", fail)
    try:
        assert "***" in json.dumps(_refused(client, "GET", MFA, "", status=400))
    finally:
        monkeypatch.undo()
        app_state.log_redactor.invalidate_secrets()


def test_unexpected_errors_are_fixed_text_and_not_stored(client, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(web, "require_auth", fail)
    response = client.get(MFA)
    assert (response.status_code, response.text) == (500, "Internal Server Error")
    assert response.headers["cache-control"] == "no-store"


def test_traffic_policy_passwords_are_known_secrets(tmp_path, monkeypatch):
    """ngrok 拒絕規則時，說明可能重複規則內容，錯誤說明會顯示在畫面上。"""
    path = tmp_path / "policy.yml"
    monkeypatch.setattr(config, "NGROK_TRAFFIC_POLICY_FILE", path)
    path.write_text("""on_http_request:
  - actions:
      - type: basic-auth
        config: {credentials: ["guest:basic-password-1"]}
      - type: openid-connect
        config: {client_id: public-client, client_secret: oidc-secret-1}
      - type: add-headers
        config: {headers: {Authorization: "Basic header-secret-1", X-Event: wedding-photos}}
""", encoding="utf-8")
    app_state.log_redactor.invalidate_secrets()
    try:
        shown = app_state.log_redactor.hide_known_secrets(
            "guest:basic-password-1 basic-password-1 oidc-secret-1 Basic header-secret-1 public-client wedding-photos basic-auth"
        )
        assert "secret-1" not in shown and "password-1" not in shown
        assert "public-client wedding-photos basic-auth" in shown
        path.write_text("not: [a policy", encoding="utf-8")
        app_state.log_redactor.invalidate_secrets()
        assert app_state.log_redactor.hide_known_secrets("照常運作") == "照常運作"
    finally:
        monkeypatch.undo()
        app_state.log_redactor.invalidate_secrets()


def test_schemas_have_no_custom_validators():
    """自訂檢查的訊息容易帶入內容；真的需要時，先確認 auth_errors 的處理方式仍足夠。"""
    for model in vars(schemas).values():
        if isinstance(model, type) and issubclass(model, BaseModel) and model is not BaseModel:
            decorators = model.__pydantic_decorators__
            assert not (decorators.field_validators or decorators.model_validators or decorators.validators), model


@pytest.mark.parametrize("key, value, problem", [
    ("admin_allowed_networks", ["192.0.2.0/24", SECRET], "第 2 項不是有效的 IP"),
    ("csrf_trusted_origins", [SECRET], "第 1 項必須是完整的來源"),
    ("cors_origins", [f"https://user:{SECRET}@example.com"], "第 1 項必須是完整的來源"),
    ("scan_sensitive_paths", [SECRET], "第 1 項必須是以 / 開頭的路徑"),
    ("scan_nested_sensitive_suffixes", [SECRET], "第 1 項必須是以 / 開頭的完整路徑結尾"),
    ("scan_sensitive_paths", [f"/{SECRET}" + "x" * 300], "第 1 項過長"),
    ("scan_nested_sensitive_suffixes", ["/admin"], "第 1 項會擋到現有網址"),
    (SECRET, 1, "有不認得的設定"),
])
def test_refused_settings_name_the_item_without_repeating_it(client, key, value, problem):
    detail = _refused(client, "PUT", config.API_ADMIN_SYSTEM_SETTINGS_ROUTE,
                      {"values": {key: value}, "password": "admin-password-1", "code": "000000"}, status=400)
    assert problem in detail
