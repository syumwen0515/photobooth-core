"""後台可調整的系統參數與存取限制。"""

import logging
import re
from typing import Any, Callable, Collection, Dict, List, Mapping, Optional

from fastapi import APIRouter, Cookie, Depends, FastAPI, HTTPException, Request
from starlette.routing import Mount

from app import app_state, auth, config, request_security, scan_guard, schemas, step_up, tunnels, web
from app.runtime_settings import ACCESS, PROTECTION, SettingsValidationError

logger = logging.getLogger(__name__)
router = APIRouter()


def _scan_route_samples(app: FastAPI) -> List[str]:
    """現有頁面、API 與靜態目錄的代表路徑（路徑參數以 x 代入），用來避免掃描清單擋到正常網址。"""
    samples = []
    for route in app.router.routes:
        path = getattr(route, "path", "") or ""
        if not path:
            continue
        sample = re.sub(r"\{[^}]+\}", "x", path)
        if isinstance(route, Mount):
            sample = sample.rstrip("/") + "/x"
        samples.append(scan_guard.normalize_scan_path(sample))
    return samples


def _system_settings_guard(request: Request, changed: Collection[str]) -> Callable[[Mapping[str, Any]], None]:
    """儲存前檢查：不能讓目前這個連線被擋在後台外、掃描清單擋到現有網址，或空間提醒晚於暫停自拍。"""
    def check(values: Mapping[str, Any]) -> None:
        if problem := request_security.access_lockout_problem(request, values):
            raise SettingsValidationError(problem)
        storage_keys = ("min_free_storage_bytes", "low_storage_warning_bytes")
        if any(key in changed for key in storage_keys) and values[storage_keys[0]] > values[storage_keys[1]]:
            raise SettingsValidationError("「磁碟空間提醒值」不能小於「暫停自拍的剩餘空間」，否則自拍已經暫停才會提醒")
        samples = _scan_route_samples(request.app)
        for sample in samples:
            if scan_guard.is_sensitive_scan_path(sample, list(values["scan_sensitive_paths"])):
                raise SettingsValidationError(f"敏感路徑清單會擋到現有網址 {sample}，請移除對應項目")
            for position, suffix in enumerate(values["scan_nested_sensitive_suffixes"], start=1):
                if sample.endswith(suffix):
                    raise SettingsValidationError(f"巢狀敏感路徑第 {position} 項會擋到現有網址 {sample}，請移除")
    return check


@router.get(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, tags=["System"], summary="系統參數（僅最高管理者）")
async def get_system_settings(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可查看系統參數")
    return {
        "settings": app_state.runtime_settings.describe(),
        "client_ip": request_security.get_client_ip(request),
        "direct_local": request_security.is_direct_local_request(request),
        "forwarded_ip_ignored": request_security.forwarded_ip_ignored(request),
    }


async def _authorize_settings(
    body: schemas.SystemSettingsUpdateRequest, pb_session: Optional[str], verification: step_up.Confirmation,
    check: Callable[[Mapping[str, Any]], None],
) -> auth.SessionPermit:
    """依實際送出的欄位採用最嚴格的分類：存取限制每次驗證，防護參數 10 分鐘內免重複，維運參數只需要是 admin。"""
    settings = app_state.runtime_settings
    guards = {settings.guard(key) for key in body.values}
    if ACCESS in guards:
        if not body.password:
            raise HTTPException(status_code=400, detail="變更後台存取限制需要輸入目前的密碼")
        settings.validate(body.values, check=check)  # 內容有誤時不要用掉驗證碼
        return await verification.confirm(body.password, body.code)
    if PROTECTION in guards:
        return step_up.ScopePermit(pb_session, step_up.CONNECTIONS)
    return auth.SessionPermit(pb_session)


@router.put(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, tags=["System"], summary="更新系統參數（僅最高管理者，立即生效）")
async def update_system_settings(
    body: schemas.SystemSettingsUpdateRequest, request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可修改系統參數")
    check = _system_settings_guard(request, body.values)
    try:
        permit = await _authorize_settings(body, pb_session, verification, check)
        async with web.sensitive_change(permit):
            changed = app_state.runtime_settings.update(body.values, check=check)
            if changed:
                tunnels.settings_saved()
    except SettingsValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    app_state.apply_runtime_settings()
    app_state.runtime_settings.save_record()
    app_state.audit_note(changed=sorted(changed))
    if changed:
        # 安全相關設定的變更以 WARNING 記錄，避免被調低的日誌等級隱藏
        logger.warning(
            "系統參數已由 %s 變更：%s", username,
            ", ".join(f"{key} {old} → {new}" for key, (old, new) in changed.items()),
        )
    return {
        "settings": app_state.runtime_settings.describe(),
        "client_ip": request_security.get_client_ip(request),
        "direct_local": request_security.is_direct_local_request(request),
        "forwarded_ip_ignored": request_security.forwarded_ip_ignored(request),
        "changed": sorted(changed),
    }
