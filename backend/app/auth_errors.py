"""帳號、鎖與兩步驟驗證的例外對應的 HTTP 回應；路由與 middleware 共用，任何一處都不會因此略過驗證。"""

import logging
from typing import Dict, Tuple, Type

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import account_lock, auth, hash_queue, master_key, mfa_accounts, private_dir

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
    elif status == 503:
        headers["Retry-After"] = "5"
        logger.error("✗ %s：%s", type(exc).__name__, exc)
    return JSONResponse(content, status_code=status, headers=headers)


async def _handle(request: Request, exc: Exception) -> JSONResponse:
    return response_for(exc)


def install(app: FastAPI) -> None:
    for kind in HANDLED:
        app.add_exception_handler(kind, _handle)
