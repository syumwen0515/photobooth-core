"""ngrok 隧道與 Traffic Policy。"""

import asyncio
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request

from app import (
    app_state, auth_errors, config, connection_settings, ngrok_manager, ngrok_policy, schemas, step_up, tunnels, web,
)

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get(f"{config.API_ADMIN_PREFIX}/ngrok/status", tags=["Ngrok"])
async def get_ngrok_status(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    return {
        "active": ngrok_manager.is_active(),
        "public_url": ngrok_manager.get_tunnel_url(),
        "has_token": connection_settings.load_ngrok_token() is not None,
        "token_from_env": connection_settings.ngrok_env_token() is not None,
        "domain": connection_settings.load_ngrok_domain(),
        "domain_from_env": connection_settings.ngrok_env_domain() is not None,
        "has_stored": connection_settings.ngrok_has_stored(),
    }


@router.post(f"{config.API_ADMIN_PREFIX}/ngrok/domain", tags=["Ngrok"])
async def save_ngrok_domain(
    request: schemas.NgrokDomainRequest, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可修改 ngrok 設定")
    if connection_settings.ngrok_env_domain() is not None:
        raise HTTPException(status_code=409, detail="自訂網域由環境變數 NGROK_DOMAIN 設定，不能在後台修改")
    try:
        domain = ngrok_manager.normalize_domain(request.domain)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        async with web.sensitive_change(permit):
            connection_settings.save_ngrok_domain(domain)
            tunnels.settings_saved()
    except auth_errors.HANDLED:
        raise
    except Exception as e:
        logger.error(f"ngrok 自訂網域儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="自訂網域儲存失敗")
    return {"domain": domain, "message": "自訂網域已儲存" if domain else "自訂網域已清除"}


@router.post(f"{config.API_ADMIN_PREFIX}/ngrok/token", tags=["Ngrok"])
async def save_ngrok_token(
    request: schemas.NgrokTokenRequest, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, str]:
    web.require_super_admin(pb_session, "僅 admin 可修改 ngrok 設定")
    if connection_settings.ngrok_env_token() is not None:
        raise HTTPException(status_code=409, detail="Auth Token 由環境變數 NGROK_AUTHTOKEN 設定，不能在後台修改")
    if not request.auth_token.strip():
        raise HTTPException(status_code=400, detail="Auth Token 不得為空")
    try:
        async with web.sensitive_change(permit):
            connection_settings.save_ngrok_token(request.auth_token.strip())
            tunnels.settings_saved()
        return {"message": "ngrok Auth Token 已儲存"}
    except auth_errors.HANDLED:
        raise
    except Exception as e:
        logger.error(f"ngrok token 儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="Token 儲存失敗")


@router.delete(f"{config.API_ADMIN_PREFIX}/ngrok/config", tags=["Ngrok"])
async def clear_ngrok_config(
    pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    """清除後台儲存的 Token 與網域；防護規則與環境變數不受影響。"""
    web.require_super_admin(pb_session, "僅 admin 可修改 ngrok 設定")
    if tunnels.in_use(tunnels.NGROK):
        raise HTTPException(status_code=409, detail="請先停止 ngrok 再清除憑證")
    try:
        async with web.sensitive_change(permit):
            connection_settings.clear_ngrok_config()
            tunnels.settings_saved()
    except OSError as e:
        logger.error(f"ngrok 憑證清除失敗: {e}")
        raise HTTPException(status_code=500, detail="ngrok 憑證清除失敗")
    return {"message": "ngrok 憑證已清除"}


def _traffic_policy_summary(policy: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not policy:
        return {"enabled": False, "rules": 0, "actions": []}
    actions = sorted({
        str(action.get("type"))
        for rules in policy.values() for rule in rules for action in rule.get("actions", [])
    })
    return {"enabled": True, "rules": sum(len(rules) for rules in policy.values()), "actions": actions}


@router.get(f"{config.API_ADMIN_PREFIX}/ngrok/traffic-policy", tags=["Ngrok"])
async def get_ngrok_traffic_policy(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可檢視 ngrok Traffic Policy")
    text = ngrok_policy.load_policy_text(config.NGROK_TRAFFIC_POLICY_FILE)
    error = None
    try:
        summary = _traffic_policy_summary(ngrok_policy.parse_policy(text))
    except ngrok_policy.PolicyValidationError as e:
        summary, error = _traffic_policy_summary(None), str(e)
    return {
        "yaml": text,
        "summary": summary,
        "error": error,
        "tunnel_active": ngrok_manager.is_active(),
        "max_bytes": config.NGROK_TRAFFIC_POLICY_MAX_BYTES,
        "templates": ngrok_policy.TEMPLATES,
    }


@router.post(f"{config.API_ADMIN_PREFIX}/ngrok/traffic-policy/validate", tags=["Ngrok"])
async def validate_ngrok_traffic_policy(request: schemas.NgrokTrafficPolicyRequest, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可修改 ngrok Traffic Policy")
    try:
        policy = ngrok_policy.parse_policy(request.yaml)
    except ngrok_policy.PolicyValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"valid": True, "summary": _traffic_policy_summary(policy)}


@router.put(f"{config.API_ADMIN_PREFIX}/ngrok/traffic-policy", tags=["Ngrok"])
async def save_ngrok_traffic_policy(
    request: schemas.NgrokTrafficPolicySaveRequest, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    # 規則可能把管理員自己擋在 ngrok 外，比照存取限制每次都要再次驗證
    username = web.require_super_admin(pb_session, "僅 admin 可修改 ngrok Traffic Policy")
    try:
        policy = ngrok_policy.parse_policy(request.yaml)
    except ngrok_policy.PolicyValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    permit = await verification.confirm(request.password, request.code)
    try:
        async with web.sensitive_change(permit):
            ngrok_policy.save_policy_text(request.yaml, config.NGROK_TRAFFIC_POLICY_FILE)
            tunnels.settings_saved()
            app_state.log_redactor.invalidate_secrets()
    except OSError as e:
        logger.error(f"ngrok Traffic Policy 儲存失敗: {e}")
        raise HTTPException(status_code=500, detail="Traffic Policy 儲存失敗")
    summary = _traffic_policy_summary(policy)
    logger.warning(
        f"⚠ {username} 更新 ngrok Traffic Policy：{summary['rules']} 條規則"
        + (f"（{', '.join(summary['actions'])}）" if summary["actions"] else "（已清除）")
    )
    applied, apply_error = None, None
    if ngrok_manager.is_active():
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, ngrok_manager.update_traffic_policy, policy)
            applied = True
        except RuntimeError as e:
            applied, apply_error = False, app_state.log_redactor.hide_known_secrets(str(e))
            logger.warning(f"⚠ ngrok Traffic Policy 即時更新失敗，下次啟動時套用: {e}")
    if applied is True:
        message = "已儲存，並已套用到執行中的 ngrok"
    elif applied is False:
        message = "已儲存，但無法即時套用到執行中的 ngrok，請停止後重新啟動 ngrok"
    else:
        message = "已儲存，下次啟動 ngrok 時套用"
    return {"summary": summary, "applied": applied, "apply_error": apply_error, "message": message}


@router.post(f"{config.API_ADMIN_PREFIX}/ngrok/start", tags=["Ngrok"])
async def start_ngrok(
    request: schemas.NgrokStartRequest, http_request: Request, pb_session: Optional[str] = Cookie(default=None),
    permit: step_up.ScopePermit = Depends(step_up.within(step_up.CONNECTIONS)),
) -> Dict[str, Any]:
    web.require_super_admin(pb_session, "僅 admin 可啟動 ngrok")
    # 優先使用 uvicorn 實際監聽的 port，避免與 PORT 設定不一致
    server = http_request.scope.get("server")
    port = server[1] if server and server[1] else (request.port or config.NGROK_DEFAULT_PORT)
    loop = asyncio.get_running_loop()
    try:
        public_url = await loop.run_in_executor(None, tunnels.start, tunnels.NGROK, port, permit)
    except tunnels.TunnelError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    has_policy = bool(ngrok_policy.load_policy_text(config.NGROK_TRAFFIC_POLICY_FILE).strip())
    return {
        "active": True,
        "public_url": public_url,
        "traffic_policy": has_policy,
        "message": "ngrok 隧道啟動成功" + ("（已套用 Traffic Policy）" if has_policy else ""),
    }


@router.post(f"{config.API_ADMIN_PREFIX}/ngrok/stop", tags=["Ngrok"])
async def stop_ngrok(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, tunnels.stop, tunnels.NGROK)
    except tunnels.TunnelError as e:
        if e.status == 500:  # 409 是有別的操作進行中，還沒有開始停止
            app_state.audit_note(**tunnels.stop_facts(tunnels.NGROK))
        raise HTTPException(status_code=e.status, detail=str(e))
    return {"active": False, "public_url": None, "message": "ngrok 隧道已關閉"}
