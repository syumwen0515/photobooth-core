"""後台還原：維護模式、替換 storage 後重新載入狀態。"""

import asyncio
import functools
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Request

from app import (
    app_state, auth, backup, cloudflared_manager, config, connection_settings, lifecycle, line_bot,
    ngrok_manager, ngrok_policy, pickup_codes, realtime, request_security, site_settings, template_store,
    thumbnails,
)
from app.routes import gallery
from app.runtime_settings import SettingsValidationError

logger = logging.getLogger(__name__)


def _ensure_storage_dirs() -> None:
    for directory in (config.INCOMING_DIR, config.BG_DIR, config.THUMB_DIR, config.FONTS_DIR, config.TEMPLATES_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def _reload_state_after_restore() -> List[str]:
    """storage 被替換後，重新載入所有記憶體快取與設定；回傳非致命警告。"""
    warnings: List[str] = []
    _ensure_storage_dirs()
    site_settings.gallery_config_cache = None
    site_settings.announcement_config_cache = None
    site_settings.selfie_config_cache = None
    template_store.templates_cache = None
    app_state.log_redactor.invalidate_secrets()
    gallery.gallery_list_cache.clear()
    realtime.photo_announcer.clear()
    try:
        app_state.runtime_settings.load()
        app_state.apply_runtime_settings()
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"系統參數載入失敗: {exc}")
    pickup_codes.code_by_file.clear()
    pickup_codes.code_to_file.clear()
    try:
        pickup_codes.load_photo_codes()
        pickup_codes.assign_codes_for_existing_incoming()
    except RuntimeError as exc:
        warnings.append(str(exc))
    try:
        thumbnails.sync_wm_font_cache()
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"浮水印快取同步失敗: {exc}")
    try:
        auth.init(config.ACCOUNTS_FILE)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"帳號資料載入失敗: {exc}")
    # 帳號可能已改變：所有人重新登入
    auth._sessions.clear()
    auth._failed_logins.clear()
    line_bot.reset()
    line_cfg = connection_settings.load_line_config()
    if line_cfg:
        try:
            connection_settings.init_line_bot(line_cfg)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"LINE BOT 初始化失敗: {exc}")
    return warnings


def _current_access_settings() -> Dict[str, Any]:
    """還原前的存取限制設定（不含被環境變數鎖定的項目，那些不受設定檔影響）。"""
    return {
        key: app_state.setting(key) for key in config.SYSTEM_ACCESS_SETTING_KEYS
        if not app_state.runtime_settings.env_locked(key)
    }


def _keep_access_if_restore_locks_out(request: Optional[Request], previous: Dict[str, Any]) -> List[str]:
    """還原的存取限制會把執行還原的管理員擋在後台外時，改回還原前的存取限制（比照儲存時的防呆）。"""
    if request is None or not previous:
        return []
    problem = request_security.access_lockout_problem(request, {key: app_state.setting(key) for key in config.SYSTEM_ACCESS_SETTING_KEYS})
    if problem is None:
        return []
    try:
        app_state.runtime_settings.update(previous)
    except (SettingsValidationError, OSError) as exc:
        logger.error(f"✗ 還原後無法改回原本的存取限制: {exc}")
        return [
            "備份中的存取限制會擋住你目前的連線，且無法自動改回原本的設定；"
            "若無法進入後台，請在伺服器上執行 python -m app.settings_cli reset-access"
        ]
    logger.warning("⚠ 備份中的存取限制會擋住執行還原的連線，已保留還原前的存取限制")
    return [
        "備份中的存取限制（IP 白名單／信任來源／CORS）會擋住你目前的連線，"
        "因此保留了還原前的存取限制；其他資料已照備份還原，需要時請到「安全 → 存取與來源限制」手動調整"
    ]


async def _reapply_ngrok_after_restore(previous_ngrok: Tuple[Optional[str], Optional[str]]) -> List[str]:
    """執行中的 ngrok 隧道不會自動讀取還原後的設定：Traffic Policy 即時重新套用，網域／Token 改變則提醒重啟。"""
    if not ngrok_manager.is_active():
        return []
    warnings: List[str] = []
    try:
        policy = ngrok_policy.load_policy(config.NGROK_TRAFFIC_POLICY_FILE)
    except ngrok_policy.PolicyValidationError as exc:
        warnings.append(f"還原後的 ngrok Traffic Policy 有誤，執行中的 ngrok 仍使用還原前的規則：{exc}")
    else:
        try:
            await asyncio.get_running_loop().run_in_executor(None, ngrok_manager.update_traffic_policy, policy)
        except RuntimeError as exc:
            warnings.append(
                f"無法把還原後的 ngrok Traffic Policy 套用到執行中的 ngrok，請停止後重新啟動 ngrok：{exc}"
            )
    if (connection_settings.load_ngrok_domain(), connection_settings.load_ngrok_token()) != previous_ngrok:
        warnings.append("ngrok 網域或 Token 已換成備份中的設定，請停止後重新啟動 ngrok 才會生效")
    return warnings


async def run_restore(pending, encryption_key: bytes, username: str, request: Optional[Request] = None) -> None:
    loop = asyncio.get_running_loop()
    result: Dict[str, Any] = {
        "state": "failed",
        "filename": pending.filename,
        "by": username,
        "started_at": time.time(),
        "previous": None,
        "warnings": [],
        "error": None,
    }
    app_state.maintenance_active = True
    logger.warning(f"⚠ {username} 開始還原備份，進入維護模式")
    try:
        await realtime.manager.disconnect_all()
        deadline = time.monotonic() + config.BACKUP_RESTORE_DRAIN_SECONDS
        while app_state.inflight_requests > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        await loop.run_in_executor(None, lifecycle.stop_incoming_watcher)
        pending_thumbs = [future for future in thumbnails.thumb_inflight.values() if not future.done()]
        if pending_thumbs:
            await asyncio.wait(pending_thumbs, timeout=config.BACKUP_RESTORE_DRAIN_SECONDS)
        previous_access = _current_access_settings()
        previous_ngrok = (connection_settings.load_ngrok_domain(), connection_settings.load_ngrok_token())
        previous_cloudflare = connection_settings.cloudflare_settings()
        previous = await loop.run_in_executor(None, functools.partial(
            backup.restore_backup, pending.path, config.STORAGE_DIR,
            encryption_key=encryption_key, require_encrypted=True,
        ))
        result["warnings"] = _reload_state_after_restore()
        result["warnings"] += _keep_access_if_restore_locks_out(request, previous_access)
        result["warnings"] += await _reapply_ngrok_after_restore(previous_ngrok)
        if cloudflared_manager.is_running() and connection_settings.cloudflare_settings() != previous_cloudflare:
            result["warnings"].append("Cloudflare Tunnel 設定已換成備份中的版本，請停止後重新啟動 Cloudflare Tunnel 才會生效")
        result["previous"] = previous.name if previous else None
        result["state"] = "done"
        logger.warning(f"✓ 備份還原完成，原資料保留於 {result['previous']}")
    except asyncio.CancelledError:
        result["error"] = "還原被中斷（服務正在關閉）"
        raise
    except Exception as exc:  # noqa: BLE001 — 失敗時 storage 維持原狀，錯誤回報後台
        result["error"] = str(exc) if isinstance(exc, (ValueError, OSError)) else "還原失敗"
        logger.exception("✗ 備份還原失敗，storage 維持原狀")
    finally:
        result["finished_at"] = time.time()
        try:
            _ensure_storage_dirs()
            lifecycle.start_incoming_watcher(loop)
        except Exception:  # noqa: BLE001
            logger.exception("✗ 還原後無法重新啟動資料夾監聽")
            result["warnings"].append("資料夾監聽無法重新啟動，請重新啟動服務")
        # 先解除維護模式再公布結果：後台看到「完成」後立即重新整理時不會再碰到維護頁
        app_state.maintenance_active = False
        app_state.restore_jobs.finish(pending, result)
