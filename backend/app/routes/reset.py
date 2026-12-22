"""系統重置。"""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Cookie

from app import (
    app_state, cloudflared_manager, config, connection_settings, line_bot, ngrok_manager, ngrok_policy,
    pickup_codes, realtime, schemas, site_settings, template_store, thumbnails, web,
)
from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post(f"{config.API_ADMIN_PREFIX}/reset", tags=["System"])
async def reset_system(
    body: Optional[schemas.PasswordConfirmRequest] = None, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可重置系統")
    # 重置會刪除所有照片、模板與設定且無法復原：再次確認密碼
    await web.confirm_password(username, body.password if body else None)

    results = {}

    # 停止並清除 ngrok 設定
    try:
        if ngrok_manager.is_active():
            ngrok_manager.stop_tunnel()
        if config.NGROK_CONFIG_FILE.exists():
            config.NGROK_CONFIG_FILE.unlink()
        ngrok_policy.clear_policy(config.NGROK_TRAFFIC_POLICY_FILE)
        try:
            from pyngrok import conf as _ngrok_conf
            _ngrok_conf.get_default().auth_token = None
        except Exception:
            pass
        results["ngrok_config"] = "已清除"
    except Exception as e:
        results["ngrok_config"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 停止並清除 Cloudflare Tunnel 設定（下載的 cloudflared 執行檔在 storage 外，保留）
    try:
        if cloudflared_manager.is_running():
            cloudflared_manager.stop()
        config.CLOUDFLARE_CONFIG_FILE.unlink(missing_ok=True)
        app_state.log_redactor.invalidate_secrets()
        results["cloudflare_config"] = "已清除"
    except Exception as e:
        results["cloudflare_config"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 清除 LINE BOT 設定
    try:
        if config.LINE_CONFIG_FILE.exists():
            config.LINE_CONFIG_FILE.unlink()
        app_state.log_redactor.invalidate_secrets()
        line_bot.reset()
        # 憑證由環境變數提供時不受重置影響，要接回去，否則 LINE BOT 會停到下次重啟
        line_cfg = connection_settings.load_line_config()
        if line_cfg:
            connection_settings.init_line_bot(line_cfg)
        results["line_config"] = "已清除（繼續使用環境變數的憑證）" if line_cfg else "已清除"
    except Exception as e:
        results["line_config"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 清除取件碼
    try:
        atomic_write_json(config.PHOTO_CODES_FILE, {}, indent=None)
        pickup_codes.code_by_file.clear()
        pickup_codes.code_to_file.clear()
        results["photo_codes"] = "已清除"
    except Exception as e:
        results["photo_codes"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 刪除拍攝照片與縮圖快取
    try:
        deleted = 0
        for p in list(config.INCOMING_DIR.iterdir()):
            if p.is_file():
                p.unlink()
                deleted += 1
        realtime.photo_announcer.clear()
        for t in list(config.THUMB_DIR.iterdir()):
            if t.is_file():
                t.unlink()
        results["incoming_photos"] = f"已刪除 {deleted} 張"
    except Exception as e:
        results["incoming_photos"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 移除底圖
    try:
        cleared = False
        for name in ("bg.jpg", "bg.webp"):
            p = config.BG_DIR / name
            if p.exists():
                p.unlink()
                cleared = True
        results["background"] = "已清除" if cleared else "無底圖，略過"
    except Exception as e:
        results["background"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 系統參數恢復預設值（環境變數仍優先）
    try:
        app_state.runtime_settings.reset()
        app_state.apply_runtime_settings()
        results["system_settings"] = "已重置為預設值"
    except Exception as e:
        results["system_settings"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 移除 favicon
    try:
        config.FAVICON_FILE.unlink(missing_ok=True)
        results["favicon"] = "已清除"
    except Exception as e:
        results["favicon"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 重置首頁文字
    try:
        if config.INDEX_TEXT_FILE.exists():
            config.INDEX_TEXT_FILE.unlink()
        results["index_text"] = "已重置為預設值"
    except Exception as e:
        results["index_text"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 重置系統公告設定
    try:
        config.ANNOUNCEMENT_CONFIG_FILE.unlink(missing_ok=True)
        site_settings.announcement_config_cache = None
        results["announcement_config"] = "已重置為預設值"
    except Exception as e:
        results["announcement_config"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 重置 Gallery 設定（含清除 in-memory 快取）
    try:
        if config.GALLERY_CONFIG_FILE.exists():
            config.GALLERY_CONFIG_FILE.unlink()
        site_settings.gallery_config_cache = None
        thumbnails.invalidate_public_thumbs()
        results["gallery_config"] = "已重置為預設值"
    except Exception as e:
        results["gallery_config"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 重置自拍活動設定與模板
    try:
        removed = 0
        for f in config.TEMPLATES_DIR.iterdir():
            if f.is_file():
                f.unlink()
                removed += 1
        for f in (config.SELFIE_CONFIG_FILE, config.TEMPLATES_META_FILE):
            f.unlink(missing_ok=True)
        site_settings.selfie_config_cache = None
        template_store.templates_cache = None
        results["selfie"] = f"已重置，刪除 {removed} 個模板" if removed else "已重置為預設值"
    except Exception as e:
        results["selfie"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    # 清除自訂字型
    try:
        cleared = 0
        for f in config.FONTS_DIR.iterdir():
            if f.is_file():
                f.unlink()
                cleared += 1
        if config.FONTS_META_FILE.exists():
            config.FONTS_META_FILE.unlink()
        results["custom_fonts"] = f"已刪除 {cleared} 個字型" if cleared else "無自訂字型，略過"
    except Exception as e:
        results["custom_fonts"] = f"{config.RESET_FAILURE_PREFIX}{e}"

    failed = [name for name, outcome in results.items() if outcome.startswith(config.RESET_FAILURE_PREFIX)]
    if failed:
        app_state.audit_note(failed=failed)
        logger.error("⚠ %s 已執行系統重置，但有 %d 項失敗: %s", username, len(failed), ", ".join(failed))
        message = f"系統重置未完成：{len(failed)} 個項目失敗，請查看下方明細後再試一次"
    else:
        logger.warning("⚠ %s 已執行系統重置", username)
        message = "系統已重置完成"
    return {"ok": not failed, "message": message, "failed": failed, "details": results}
