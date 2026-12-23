"""系統重置。"""

import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from fastapi import APIRouter, Cookie

from app import (
    app_state, cloudflared_manager, config, connection_settings, errors, ngrok_manager, ngrok_policy,
    photo_library, photo_stats, pickup_codes, realtime, schemas, site_settings, template_store, thumbnails, web,
)
from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)
router = APIRouter()


def _delete_files_in(directory: Path) -> int:
    files = [path for path in directory.iterdir() if path.is_file()]
    for path in files:
        path.unlink()
    return len(files)


def _reset_ngrok() -> str:
    if ngrok_manager.is_active():
        ngrok_manager.stop_tunnel()
    config.NGROK_CONFIG_FILE.unlink(missing_ok=True)
    ngrok_policy.clear_policy(config.NGROK_TRAFFIC_POLICY_FILE)
    try:
        from pyngrok import conf as ngrok_conf
        ngrok_conf.get_default().auth_token = None
    except Exception:
        pass
    return "已清除"


def _reset_cloudflare() -> str:
    # 下載的 cloudflared 執行檔在 storage 外，保留
    if cloudflared_manager.is_running():
        cloudflared_manager.stop()
    config.CLOUDFLARE_CONFIG_FILE.unlink(missing_ok=True)
    app_state.log_redactor.invalidate_secrets()
    return "已清除"


def _reset_line() -> str:
    config.LINE_CONFIG_FILE.unlink(missing_ok=True)
    app_state.log_redactor.invalidate_secrets()
    # 憑證由環境變數提供時不受重置影響，要接回去，否則 LINE BOT 會停到下次重啟
    return "已清除（繼續使用環境變數的憑證）" if connection_settings.reload_line_bot() else "已清除"


def _reset_photo_codes() -> str:
    atomic_write_json(config.PHOTO_CODES_FILE, {}, indent=None)
    pickup_codes.code_by_file.clear()
    pickup_codes.code_to_file.clear()
    return "已清除"


def _reset_photos() -> str:
    deleted = _delete_files_in(config.INCOMING_DIR)
    realtime.photo_announcer.clear()
    photo_library.gallery_list_cache.clear()
    _delete_files_in(config.THUMB_DIR)
    return f"已刪除 {deleted} 張"


def _reset_background() -> str:
    existing = [path for path in (config.BG_DIR / "bg.jpg", config.BG_DIR / "bg.webp") if path.exists()]
    for path in existing:
        path.unlink()
    return "已清除" if existing else "無底圖，略過"


def _reset_system_settings() -> str:
    app_state.runtime_settings.reset()  # 環境變數仍優先
    app_state.apply_runtime_settings()
    return "已重置為預設值"


def _reset_favicon() -> str:
    config.FAVICON_FILE.unlink(missing_ok=True)
    return "已清除"


def _reset_index_text() -> str:
    config.INDEX_TEXT_FILE.unlink(missing_ok=True)
    return "已重置為預設值"


def _reset_announcement() -> str:
    config.ANNOUNCEMENT_CONFIG_FILE.unlink(missing_ok=True)
    site_settings.clear_cache()
    return "已重置為預設值"


def _reset_gallery() -> str:
    config.GALLERY_CONFIG_FILE.unlink(missing_ok=True)
    site_settings.clear_cache()
    thumbnails.invalidate_public_thumbs()
    return "已重置為預設值"


def _reset_gallery_hidden() -> str:
    config.GALLERY_HIDDEN_FILE.unlink(missing_ok=True)
    site_settings.clear_cache()
    return "已清除"


def _reset_stats() -> str:
    config.PHOTO_STATS_FILE.unlink(missing_ok=True)
    photo_stats.clear_cache()
    return "已歸零"


def _reset_selfie() -> str:
    removed = _delete_files_in(config.TEMPLATES_DIR)
    config.SELFIE_CONFIG_FILE.unlink(missing_ok=True)
    config.TEMPLATES_META_FILE.unlink(missing_ok=True)
    site_settings.clear_cache()
    template_store.clear_cache()
    return f"已重置，刪除 {removed} 個模板" if removed else "已重置為預設值"


def _reset_fonts() -> str:
    cleared = _delete_files_in(config.FONTS_DIR)
    config.FONTS_META_FILE.unlink(missing_ok=True)
    return f"已刪除 {cleared} 個字型" if cleared else "無自訂字型，略過"


# 依序執行；每一項各自成敗，其中一項失敗不影響其他項目。新增 storage 設定時在這裡加一項。
_RESET_STEPS: Tuple[Tuple[str, Callable[[], str]], ...] = (
    ("ngrok_config", _reset_ngrok),
    ("cloudflare_config", _reset_cloudflare),
    ("line_config", _reset_line),
    ("photo_codes", _reset_photo_codes),
    ("incoming_photos", _reset_photos),
    ("background", _reset_background),
    ("system_settings", _reset_system_settings),
    ("favicon", _reset_favicon),
    ("index_text", _reset_index_text),
    ("announcement_config", _reset_announcement),
    ("gallery_config", _reset_gallery),
    ("gallery_hidden", _reset_gallery_hidden),
    ("photo_stats", _reset_stats),
    ("selfie", _reset_selfie),
    ("custom_fonts", _reset_fonts),
)


@router.post(f"{config.API_ADMIN_PREFIX}/reset", tags=["System"])
async def reset_system(
    body: Optional[schemas.PasswordConfirmRequest] = None, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    username = web.require_super_admin(pb_session, "僅 admin 可重置系統")
    # 重置會刪除所有照片、模板與設定且無法復原：再次確認密碼
    await web.confirm_password(username, body.password if body else None)

    results: Dict[str, str] = {}
    failed = []
    for name, step in _RESET_STEPS:
        try:
            results[name] = step()
        except Exception as exc:  # noqa: BLE001 — 逐項回報，不讓一項失敗中斷其餘項目
            failed.append(name)
            logger.exception("系統重置步驟失敗: %s", name)
            results[name] = f"失敗: {errors.public_error(exc)}"

    if failed:
        app_state.audit_note(failed=failed)
        logger.error("⚠ %s 已執行系統重置，但有 %d 項失敗: %s", username, len(failed), ", ".join(failed))
        message = f"系統重置未完成：{len(failed)} 個項目失敗，請查看下方明細後再試一次"
    else:
        logger.warning("⚠ %s 已執行系統重置", username)
        message = "系統已重置完成"
    return {"ok": not failed, "message": message, "failed": failed, "details": results}
