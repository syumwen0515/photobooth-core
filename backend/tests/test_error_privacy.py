"""錯誤回應不含使用者送出的內容或已設定的憑證，但仍說得出哪個欄位有什麼問題。"""
import json

import pytest
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from app import app_state, auth, auth_errors, config, main, schemas, tunnels
from mfa_helpers import enable

SECRET = "TOP-SECRET-VALUE"
LOGIN = "/api/auth/login"
MFA = "/api/admin/mfa"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json")
    auth.add_account("admin", "admin-password-1")
    enable("admin")
    client = TestClient(main.app, raise_server_exceptions=False)
    client.cookies.set(config.SESSION_COOKIE_NAME, auth.create_session("admin"))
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
    """ngrok 的錯誤說明會重複設定的 Token，而啟動通道不限 admin。"""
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


def test_schemas_have_no_custom_validators():
    """自訂檢查的訊息容易帶入內容；真的需要時，先確認 auth_errors 的處理方式仍足夠。"""
    for model in vars(schemas).values():
        if isinstance(model, type) and issubclass(model, BaseModel) and model is not BaseModel:
            decorators = model.__pydantic_decorators__
            assert not (decorators.field_validators or decorators.model_validators or decorators.validators), model
