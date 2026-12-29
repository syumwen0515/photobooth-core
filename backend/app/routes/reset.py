"""系統重置。"""

import asyncio
import inspect
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request

from app import (
    app_state, backup, config, connection_settings, errors, intake_gate, ngrok_policy, persistence,
    photo_library, photo_stats, pickup_access, pickup_codes, realtime, schemas, site_settings, step_up, storage_jobs, template_store, thumbnails,
    tunnels, web,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _delete_files_in(directory: Path) -> int:
    """刪除資料夾裡的所有檔案；有檔案刪不掉時仍會刪完其他的，最後才回報失敗的檔名。"""
    deleted, failures = 0, []
    for path in [path for path in directory.iterdir() if path.is_file()]:
        try:
            path.unlink()
            deleted += 1
        except OSError as exc:
            logger.warning("檔案刪除失敗: %s（%s）", path, exc)
            failures.append(f"{path.name}（{errors.public_error(exc)}）")
    _raise_if_failed(deleted, failures)
    return deleted


def _raise_if_failed(deleted: int, failures: List[str]) -> None:
    if failures:
        raise ValueError(f"已刪除 {deleted} 個，還有 {len(failures)} 個刪不掉：{'、'.join(failures[:config.RESET_FAILURE_LIST_LIMIT])}"
                         + ("…" if len(failures) > config.RESET_FAILURE_LIST_LIMIT else ""))


def _require_tunnel_stopped(provider: str) -> None:
    """憑證可能來自環境變數，清除設定不代表通道不會再啟動：程序沒有確定結束，或停止的紀錄沒有寫入，都不能回報成功。"""
    if problem := tunnels.stop_problem(provider):
        raise ValueError(problem)


def _reset_ngrok() -> str:
    tunnels.forget(tunnels.NGROK)
    connection_settings.clear_ngrok_config()
    ngrok_policy.clear_policy(config.NGROK_TRAFFIC_POLICY_FILE)
    _require_tunnel_stopped(tunnels.NGROK)
    return "已清除"


def _reset_cloudflare() -> str:
    # 下載的 cloudflared 執行檔在 storage 外，保留
    tunnels.forget(tunnels.CLOUDFLARE)
    connection_settings.clear_cloudflare_config()
    _require_tunnel_stopped(tunnels.CLOUDFLARE)
    return "已清除"


def _reset_line() -> str:
    connection_settings.clear_line_config()
    # 憑證由環境變數提供時不受重置影響，要接回去，否則 LINE BOT 會停到下次重啟
    return "已清除（繼續使用環境變數的憑證）" if connection_settings.reload_line_bot() else "已清除"


def _delete_all_photos() -> Tuple[List[str], List[str], List[str]]:
    """刪除照片檔案並停用取件碼；回傳 (已刪除, 失敗說明, 紀錄還要清掉的檔名)。照片多時要花一段時間，在執行緒裡進行。"""
    photos = [path for path in config.INCOMING_DIR.iterdir() if path.is_file()]  # 開始刪除之後才送來的照片留到重置結束再收件
    deleted, failures = photo_library.delete_photos(photos, forget=False)
    gone = list(dict.fromkeys([*deleted, *photo_library.missing_photos()]))
    pickup_codes.forget_codes(gone)
    if not failures:
        pickup_access.clear()
    return deleted, failures, gone


def _finish_photos(deleted: List[str], failures: List[str], gone: List[str]) -> str:
    photo_library.forget_records(gone)
    _raise_if_failed(len(deleted), failures)
    realtime.photo_announcer.clear()
    _delete_files_in(config.THUMB_DIR)
    return f"已刪除 {len(deleted)} 張"


def _reset_photos() -> str:
    """刪掉的照片才清除取件碼：刪不掉的照片還在磁碟上，要留著取件碼才找得到、也才能再刪一次。"""
    return _finish_photos(*_delete_all_photos())


async def _reset_photos_in_thread() -> str:
    return _finish_photos(*await asyncio.get_running_loop().run_in_executor(None, _delete_all_photos))


def _reset_background() -> str:
    existing = [path for path in (config.BG_DIR / "bg.jpg", config.BG_DIR / "bg.webp") if path.exists()]
    for path in existing:
        path.unlink()
    return "已清除" if existing else "無底圖，略過"


def _reset_system_settings() -> str:
    app_state.runtime_settings.reset()  # 環境變數仍優先
    app_state.apply_runtime_settings()
    app_state.runtime_settings.save_record()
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


def _reset_damaged_files() -> str:
    """損壞後另外保留的設定檔原檔（可能含憑證片段）。"""
    folder = config.STORAGE_DIR / persistence.DAMAGED_DIR_NAME
    removed = _delete_files_in(folder) if folder.is_dir() else 0
    persistence.clear_damaged()
    return "已清除" if removed else "沒有損壞的設定檔，略過"


def _delete_previous(names: List[str]) -> str:
    """刪除還原備份時保留的舊資料；其中一份刪不掉時仍繼續刪其他的。"""
    deleted, failures = 0, []
    for name in names:
        try:
            backup.delete_pre_restore_dir(name, config.STORAGE_DIR)
            deleted += 1
        except (OSError, ValueError) as exc:
            logger.warning("還原前資料刪除失敗: %s（%s）", name, exc)
            failures.append(f"{name}（{errors.public_error(exc)}）")
    _raise_if_failed(deleted, failures)
    return f"已刪除 {deleted} 份"


# 依序執行；每一項各自成敗，其中一項失敗不影響其他項目。新增 storage 設定時在這裡加一項。
_RESET_STEPS: Tuple[Tuple[str, Callable[[], Union[str, Awaitable[str]]]], ...] = (
    ("ngrok_config", _reset_ngrok),
    ("cloudflare_config", _reset_cloudflare),
    ("line_config", _reset_line),
    ("incoming_photos", _reset_photos_in_thread),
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
    ("damaged_files", _reset_damaged_files),
)


_running: Optional["asyncio.Task[Dict[str, Any]]"] = None  # 保留參照，請求取消後不會被回收


@router.post(f"{config.API_ADMIN_PREFIX}/reset", tags=["System"])
async def reset_system(
    request: Request, body: Optional[schemas.ResetRequest] = None, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    global _running
    username = web.require_super_admin(pb_session, "僅 admin 可重置系統")
    # 重置會刪除所有照片、模板與設定且無法復原：每次再次驗證
    storage_jobs.require_free()
    permit = await verification.confirm(body.password if body else None, body.code if body else "")
    async with web.sensitive_change(permit):
        storage_jobs.require_idle(request)
        app_state.reset_active = True
        # 請求中途取消不會停止正在刪除照片的執行緒：全部做完才解除互斥
        _running = asyncio.get_running_loop().create_task(_exclusive_reset(username, body.delete_previous if body else []))
    return await asyncio.shield(_running)


async def _exclusive_reset(username: str, delete_previous: List[str]) -> Dict[str, Any]:
    try:
        if not await intake_gate.close(config.BACKUP_RESTORE_DRAIN_SECONDS):
            raise HTTPException(status_code=409, detail="還有照片正在收件或處理，沒有重置任何資料。請稍後再試一次")
        return await _run_reset(username, delete_previous)
    finally:
        intake_gate.reopen()
        app_state.reset_active = False


async def _run_reset(username: str, delete_previous: List[str]) -> Dict[str, Any]:
    results: Dict[str, str] = {}
    failed = []
    for name, step in _RESET_STEPS:
        try:
            result = step()
            results[name] = await result if inspect.isawaitable(result) else result
        except Exception as exc:  # noqa: BLE001 — 逐項回報，不讓一項失敗中斷其餘項目
            failed.append(name)
            logger.exception("系統重置步驟失敗: %s", name)
            results[name] = f"失敗: {errors.public_error(exc)}"

    await realtime.announce_deleted(1)  # 數量在 results 的說明裡；這裡只是讓其他後台頁面重新載入
    loop = asyncio.get_running_loop()
    if delete_previous:
        try:
            results["pre_restore"] = await loop.run_in_executor(None, _delete_previous, delete_previous)
        except Exception as exc:  # noqa: BLE001
            failed.append("pre_restore")
            logger.exception("還原前保留的資料刪除失敗")
            results["pre_restore"] = f"失敗: {errors.public_error(exc)}"
    remaining = await loop.run_in_executor(None, backup.list_pre_restore_dirs, config.STORAGE_DIR)

    if failed:
        app_state.audit_note(failed=failed)
        logger.error("⚠ %s 已執行系統重置，但有 %d 項失敗: %s", username, len(failed), ", ".join(failed))
        message = f"系統重置未完成：{len(failed)} 個項目失敗，請查看下方明細後再試一次"
    else:
        logger.warning("⚠ %s 已執行系統重置", username)
        message = "系統已重置完成"
    return {"ok": not failed, "message": message, "failed": failed, "details": results, "remaining_previous": remaining}
