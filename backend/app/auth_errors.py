"""例外對應的 HTTP 回應；路由與 middleware 共用，任何一處都不會因此略過驗證。

錯誤回應不含使用者送出的內容，也不含已設定的憑證：密碼、驗證碼、復原碼與 Token 可能出現在任何欄位。
"""

import logging
from typing import Any, Dict, FrozenSet, List, Tuple, Type

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from app import account_lock, app_state, auth, hash_queue, master_key, mfa_accounts, private_dir, schemas

logger = logging.getLogger(__name__)

_STATUS: Dict[Type[Exception], Tuple[int, str]] = {
    auth.SessionRevokedError: (401, ""),
    auth.AccountsUnavailableError: (503, "帳號資料無法讀取，後台暫時停用；請在主機上檢查系統日誌"),
    account_lock.AccountLockError: (503, ""),
    private_dir.PrivateDirError: (503, "保存兩步驟驗證金鑰的資料夾有問題，後台登入與帳號變更暫時停用；請在主機上執行 mfa-check"),
    master_key.MasterKeyError: (503, "兩步驟驗證的主金鑰無法使用；請在主機上執行 mfa-check"),
    hash_queue.BusyError: (503, ""),
    mfa_accounts.MfaError: (403, ""),
}
HANDLED = tuple(_STATUS)


def response_for(exc: Exception) -> JSONResponse:
    status, detail = next(value for kind, value in _STATUS.items() if isinstance(exc, kind))
    content = {"detail": detail or str(exc)}
    headers = {}
    if isinstance(exc, mfa_accounts.MfaError):
        status = exc.status
        content["reason"] = exc.reason
        if scope := getattr(exc, "scope", None):  # 前端要知道該通過哪一個範圍
            content["scope"] = scope
    elif status == 503:
        headers["Retry-After"] = "5"
        logger.error("✗ %s：%s", type(exc).__name__, exc)
    return JSONResponse(content, status_code=status, headers=headers)


async def _handle(request: Request, exc: Exception) -> JSONResponse:
    return response_for(exc)


_MODEL_FIELDS: FrozenSet[str] = frozenset(
    name for model in vars(schemas).values() if isinstance(model, type) and issubclass(model, BaseModel)
    for name in model.model_fields
)
_PLACES = frozenset({"body", "query", "path", "header", "cookie"})
# 只有這些類型的訊息可以顯示：文字由 Pydantic 或 FastAPI 固定，最多帶欄位規則（例如長度上限）。
# 其他類型（自訂檢查、以後新增的類型）的訊息可能由輸入內容組成，一律換成固定說明
_KNOWN_MESSAGE_TYPES: FrozenSet[str] = frozenset({
    "missing", "json_invalid", "model_type", "model_attributes_type", "dict_type", "list_type",
    "string_type", "string_too_short", "string_too_long", "string_unicode",
    "bool_type", "bool_parsing", "int_type", "int_parsing", "int_parsing_size", "int_from_float",
    "float_type", "float_parsing", "finite_number", "literal_error", "enum",
    "greater_than", "greater_than_equal", "less_than", "less_than_equal", "too_short", "too_long",
})
_UNKNOWN_MESSAGE = ("invalid", "欄位內容不正確")


def _known_fields(request: Request) -> FrozenSet[str]:
    dependant = getattr(request.scope.get("route"), "dependant", None)
    if dependant is None:
        return _MODEL_FIELDS
    params = (*dependant.path_params, *dependant.query_params, *dependant.header_params, *dependant.cookie_params,
              *dependant.body_params)
    return _MODEL_FIELDS | {param.alias for param in params}


def _safe_errors(request: Request, exc: RequestValidationError) -> List[Dict[str, Any]]:
    """只留下欄位、原因與類型。FastAPI 預設還會附上 input，內容就是使用者送出的密碼或驗證碼。"""
    known = _PLACES | _known_fields(request)
    safe = []
    for error in exc.errors():
        kind, message = (error["type"], error["msg"]) if error["type"] in _KNOWN_MESSAGE_TYPES else _UNKNOWN_MESSAGE
        # 位置中的名稱可能是使用者自訂的鍵；不認得的不顯示
        loc = [part if isinstance(part, int) or part in known else "?" for part in error["loc"]]
        safe.append({"type": kind, "loc": loc, "msg": message})
    return safe


async def _handle_invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse({"detail": _safe_errors(request, exc)}, status_code=422)


def _hide_secrets(detail: Any) -> Any:
    if isinstance(detail, str):
        return app_state.log_redactor.hide_known_secrets(detail)
    if isinstance(detail, dict):
        return {_hide_secrets(key): _hide_secrets(value) for key, value in detail.items()}
    if isinstance(detail, (list, tuple)):
        return [_hide_secrets(item) for item in detail]
    return detail


async def _handle_http_error(request: Request, exc: HTTPException) -> Response:
    """外部程式（例如 ngrok）的錯誤說明可能帶有設定中的 Token。"""
    exc.detail = _hide_secrets(exc.detail)
    return await http_exception_handler(request, exc)


async def _handle_unexpected(request: Request, exc: Exception) -> Response:
    """程式錯誤：內容固定，詳情只在日誌。這個回應不經過 middleware，no-store 要在這裡加。"""
    return PlainTextResponse("Internal Server Error", status_code=500, headers={"Cache-Control": "no-store"})


def install(app: FastAPI) -> None:
    for kind in HANDLED:
        app.add_exception_handler(kind, _handle)
    app.add_exception_handler(RequestValidationError, _handle_invalid_request)
    app.add_exception_handler(HTTPException, _handle_http_error)
    app.add_exception_handler(Exception, _handle_unexpected)
