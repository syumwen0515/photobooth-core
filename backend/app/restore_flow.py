"""後台還原：維護模式、替換 storage 後重新載入狀態。"""

import asyncio
import contextlib
import functools
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Request

from app import (
    app_state, auth, backup, cloudflared_manager, config, connection_settings, errors, intake_gate, lifecycle, mfa_limits, mfa_tickets,
    ngrok_manager, ngrok_policy, persistence, photo_library, photo_stats, pickup_access, pickup_codes, realtime, request_security,
    settings_files, site_settings, template_store, thumbnails, tunnels,
)
from app.runtime_settings import SettingsValidationError

logger = logging.getLogger(__name__)


class RestoreNotStartedError(RuntimeError):
    """還沒動到 storage 就取消還原；已驗證的備份保留，可以直接再試一次。"""


async def _wait_for_requests() -> None:
    """等進行中的請求結束。逾時就取消還原：硬繼續的話，那些操作寫入的照片或設定會遺失。"""
    deadline = time.monotonic() + config.BACKUP_RESTORE_DRAIN_SECONDS
    while app_state.inflight_requests > 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    if app_state.inflight_requests > 0:
        raise RestoreNotStartedError(
            f"等了 {config.BACKUP_RESTORE_DRAIN_SECONDS} 秒，還有 {app_state.inflight_requests} 個操作沒有完成"
            "（例如照片上傳或自拍合成），已取消還原。請稍後再按一次「確認還原」"
        )


async def _wait_for_intake() -> None:
    """等進行中的相機收件、發布與取件授權變更結束；它們的寫檔在執行緒裡，不算在請求裡。"""
    if not await intake_gate.close(config.BACKUP_RESTORE_DRAIN_SECONDS):
        raise RestoreNotStartedError("還有照片正在收件或處理，已取消還原。請稍後再按一次「確認還原」")
    if not await asyncio.get_running_loop().run_in_executor(None, pickup_access.retry_save):
        raise RestoreNotStartedError("有停用的取件碼還沒有保存到磁碟，已取消還原。請先檢查磁碟空間")


async def _wait_for_thumbnails() -> None:
    """停止資料夾監聽後，等背景縮圖結束（監聽停止前可能還有新照片）。"""
    running = [future for future in thumbnails.thumb_inflight.values() if not future.done()]
    if running and (await asyncio.wait(running, timeout=config.BACKUP_RESTORE_DRAIN_SECONDS))[1]:
        raise RestoreNotStartedError("縮圖還沒有處理完，已取消還原。請稍後再按一次「確認還原」")


def _ensure_storage_dirs() -> None:
    config.create_storage_dirs()


async def _finish_even_if_cancelled(future: "asyncio.Future[Any]") -> Any:
    """取消不會停止已經在替換資料的執行緒：等它有結果才往下走，否則會在替換途中恢復服務。"""
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([future])
        if not future.cancelled():
            future.exception()  # 已經取得，避免日誌出現沒有人處理的例外
        raise


def _reload_photos_after_restore() -> List[str]:
    """重新載入取件授權，並處理資料夾裡沒有紀錄的照片；回傳還不能完整讀取的照片。照片多時要一段時間，在執行緒裡進行；這時其他工作都已停止。"""
    _ensure_storage_dirs()
    persistence.clear_damaged()
    photo_stats.clear_cache()
    pickup_codes.load_photo_codes()
    return photo_library.take_in_existing()


def _reload_state_after_restore() -> List[str]:
    """storage 被替換後，重新載入其他記憶體快取與設定（帳號另由 auth.init 載入）；回傳非致命警告。

    存取限制或取件碼不能載入時拋出例外，和服務啟動時一樣不可繼續：會用錯的限制，或重新指派取件碼。
    """
    warnings: List[str] = []
    site_settings.clear_cache()
    template_store.clear_cache()
    app_state.log_redactor.invalidate_secrets()
    photo_library.gallery_list_cache.clear()
    realtime.photo_announcer.clear()
    app_state.runtime_settings.load(strict=True)
    app_state.apply_runtime_settings()
    app_state.runtime_settings.save_record()
    try:
        thumbnails.sync_wm_font_cache()
    except Exception as exc:  # noqa: BLE001
        logger.exception("浮水印快取同步失敗")
        warnings.append(f"浮水印快取同步失敗: {errors.public_error(exc)}")
    # 帳號可能已改變：所有人重新登入
    auth._sessions.clear()
    auth._failed_logins.clear()
    mfa_tickets.clear()
    mfa_limits.clear()
    connection_settings.reload_line_bot()
    settings_files.check()
    tunnels.settings_saved()
    tunnels.end_event_mode("restored")  # 替換資料之前已經結束；這裡只是確保重新載入之後不會留著
    tunnels.save()  # 備份當時的通道狀態不適用於現在：維持還原前正在執行（或沒有執行）的通道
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
    watcher_stopped = storage_uncertain = False
    unfinished: List[str] = []
    settle = app_state.restore_jobs.finish
    app_state.maintenance_active = True
    logger.warning(f"⚠ {username} 開始還原備份，進入維護模式")
    try:
        await realtime.manager.disconnect_all()
        await _wait_for_requests()
        watcher_stopped = True
        await loop.run_in_executor(None, lifecycle.stop_incoming_watcher)
        await _wait_for_thumbnails()
        await _wait_for_intake()
        previous_access = _current_access_settings()
        previous_ngrok = (connection_settings.load_ngrok_domain(), connection_settings.load_ngrok_token())
        previous_cloudflare = connection_settings.cloudflare_settings()
        notices: List[str] = []
        replacing = loop.run_in_executor(None, functools.partial(
            backup.restore_backup, pending.path, config.STORAGE_DIR,
            encryption_key=encryption_key, require_encrypted=True, end_event_mode=tunnels.prepare_restore, notices=notices,
        ))
        try:
            previous = await _finish_even_if_cancelled(replacing)
        except asyncio.CancelledError:
            storage_uncertain = True  # 服務正在關閉；資料可能已經替換，但還沒有重新載入
            raise
        storage_uncertain = True  # 已經替換，重新載入之前不可恢復服務
        # 補齊舊備份缺少的帳號欄位：會等待帳號鎖，也可能需要計算密碼雜湊
        await _finish_even_if_cancelled(loop.run_in_executor(None, auth.init, config.ACCOUNTS_FILE))
        unfinished = await _finish_even_if_cancelled(loop.run_in_executor(None, _reload_photos_after_restore))
        result["warnings"] = notices + _reload_state_after_restore()
        storage_uncertain = False
        if problem := backup.journal_problem(config.STORAGE_DIR):
            result["warnings"].append(problem)
        result["warnings"] += _keep_access_if_restore_locks_out(request, previous_access)
        if previous_access.get("admin_allowed_networks") and not app_state.setting("admin_allowed_networks"):
            result["warnings"].append("備份裡沒有 IP 白名單，還原後任何來源都能開啟後台登入頁。需要時請到「安全 → 存取與來源限制」重新設定")
        result["warnings"] += await _reapply_ngrok_after_restore(previous_ngrok)
        if cloudflared_manager.is_running() and connection_settings.cloudflare_settings() != previous_cloudflare:
            result["warnings"].append("Cloudflare Tunnel 設定已換成備份中的版本，請停止後重新啟動 Cloudflare Tunnel 才會生效")
        lifecycle.verify_line_in_background()
        result["previous"] = previous.name if previous else None
        result["state"] = "done"
        logger.warning(f"✓ 備份還原完成，原資料保留於 {result['previous']}")
    except asyncio.CancelledError:
        result["error"] = "還原被中斷（服務正在關閉）"
        raise
    except RestoreNotStartedError as exc:
        settle = app_state.restore_jobs.release
        result["error"] = str(exc)
        logger.warning("⚠ %s", exc)
    except backup.InterruptedRestoreError as exc:
        storage_uncertain = True
        result["error"] = f"{errors.public_error(exc)}。網站維持在維護模式，請檢查後重新啟動服務"
        logger.critical("✗ 備份還原失敗，而且無法回到還原前，網站維持在維護模式：%s", exc)
    except Exception as exc:  # noqa: BLE001 — 還沒有替換時 storage 維持原狀，錯誤回報後台
        if storage_uncertain:  # 記憶體裡還是還原前的取件碼與設定，繼續服務會蓋掉還原的資料
            result["error"] = (
                f"資料已經還原，但重新載入失敗（{errors.public_error(exc)}）。網站維持在維護模式，請重新啟動服務；"
                "仍然不能啟動時，停止服務後用指令列還原另一份備份"
            )
            logger.critical("✗ 資料已經還原，但重新載入失敗，網站維持在維護模式", exc_info=True)
            return
        result["error"] = errors.public_error(exc) if isinstance(exc, (ValueError, OSError)) else "還原失敗"
        logger.exception("✗ 備份還原失敗，storage 維持原狀")
    finally:
        result["finished_at"] = time.time()
        try:
            if watcher_stopped and not storage_uncertain:
                _ensure_storage_dirs()
                lifecycle.start_incoming_watcher(loop)
        except Exception:  # noqa: BLE001
            logger.exception("✗ 還原後無法重新啟動資料夾監聽")
            result["warnings"].append("資料夾監聽無法重新啟動，請重新啟動服務")
        # 先解除維護模式再公布結果：後台看到「完成」後立即重新整理時不會再碰到維護頁
        app_state.maintenance_active = storage_uncertain
        if not storage_uncertain:
            intake_gate.reopen()
            lifecycle.finish_unfinished(unfinished)
        settle(pending, result)
