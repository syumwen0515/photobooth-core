"""服務的啟動與關閉、背景工作與資料夾監聽。"""

import asyncio
import gc
import logging
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlsplit

from fastapi import FastAPI
from uvicorn.config import Config as UvicornConfig

from app import (
    app_state, auth, backup, config, connection_settings, intake_gate, line_bot, master_key, mfa_accounts, mfa_limits, mfa_tickets,
    photo_library, photo_stats, pickup_access, pickup_arrivals, pickup_codes, rate_limits, realtime, scan_guard, settings_files,
    storage_lock, thumbnails, tunnels,
)
from app.watcher import arrivals, start_watcher

logger = logging.getLogger(__name__)


async def _session_cleanup_task() -> None:
    """每小時清理一次過期 session 與速率限制紀錄，防止記憶體無限成長。"""
    while True:
        await asyncio.sleep(3600)
        removed = auth.cleanup_expired_sessions()
        if removed:
            logger.info(f"✓ 已清理 {removed} 個過期 session")
        now = time.monotonic()
        for log, window in (
            (rate_limits.code_request_log, config.PUBLIC_RATE_WINDOW),
            (rate_limits.template_request_log, config.PUBLIC_RATE_WINDOW),
            (rate_limits.gallery_request_log, config.PUBLIC_RATE_WINDOW),
            (rate_limits.login_request_log, config.LOGIN_RATE_WINDOW),
            (rate_limits.selfie_request_log, config.SELFIE_RATE_WINDOW),
        ):
            for ip in [ip for ip, times in log.items() if not any(t > now - window for t in times)]:
                del log[ip]
        pickup_codes.cleanup_pickup_records(now)
        scan_guard.cleanup_scan_records(now)
        auth.cleanup_failed_logins()
        await asyncio.get_running_loop().run_in_executor(None, mfa_tickets.cleanup)
        mfa_limits.cleanup()
        app_state.backup_jobs.expire()
        await _remove_orphan_thumbs()


async def _remove_orphan_thumbs() -> None:
    if app_state.maintenance_active:
        return
    try:
        removed = await asyncio.get_running_loop().run_in_executor(None, thumbnails.remove_orphans)
    except OSError as exc:  # 清除失敗不可讓背景工作停止
        logger.warning("縮圖清理失敗: %s", exc)
        return
    if removed:
        logger.info(f"✓ 已清理 {removed} 個沒有原圖的縮圖")


async def _session_watch_task() -> None:
    """其他程序（伺服器指令）改過帳號時，讓閒置的後台連線也在幾秒內失效，並記下重設。"""
    lock_problem_logged = False
    while True:
        try:
            await realtime.manager.disconnect_revoked()
            mfa_accounts.report_server_changes()  # 啟動時先記下現況，之後的重設才不會漏報
        except auth.AccountsUnavailableError:
            pass  # 連線已經關閉；帳號資料恢復後才繼續比對
        except Exception:  # noqa: BLE001 — 檢查失敗不可讓背景工作停止
            logger.exception("✗ 登入狀態檢查失敗")
        problem = storage_lock.service_problem()
        if problem and not lock_problem_logged:
            logger.error("✗ %s", problem)
        lock_problem_logged = problem is not None
        await asyncio.sleep(config.SESSION_CHECK_INTERVAL_SECONDS)


perf_history: "deque[Dict[str, Any]]" = deque(maxlen=config.PERF_HISTORY_SIZE)


async def _backup_housekeeping_task() -> None:
    """定期刪除逾時未下載的備份與逾時未完成的待還原備份（不必等管理員開啟後台）。"""
    while True:
        await asyncio.sleep(config.BACKUP_HOUSEKEEPING_INTERVAL_SECONDS)
        try:
            app_state.backup_jobs.expire()
            app_state.restore_jobs.expire()
            app_state.log_store.release_idle(config.LOG_CACHE_IDLE_SECONDS)
            app_state.audit_log.release_idle(config.LOG_CACHE_IDLE_SECONDS)
        except Exception:  # noqa: BLE001 — 清除失敗不可讓背景工作停止
            logger.exception("✗ 備份暫存檔清除失敗")


async def _system_settings_watch_task() -> None:
    """設定檔被外部修改時（例如透過 SSH 執行 python -m app.settings_cli）自動套用，不需重新啟動。"""
    while True:
        await asyncio.sleep(config.SYSTEM_SETTINGS_RELOAD_INTERVAL_SECONDS)
        try:
            if app_state.runtime_settings.reload_if_changed():
                app_state.apply_runtime_settings()
                if app_state.runtime_settings.problem is None:
                    logger.warning("系統參數設定檔已在伺服器上被修改，已重新載入")
            app_state.runtime_settings.save_record()
        except Exception:  # noqa: BLE001 — 讀取失敗不可讓背景工作停止
            logger.exception("✗ 系統參數設定檔重新載入失敗")


async def _tunnel_watch_task() -> None:
    """外網通道意外中斷或服務重開後自動恢復。"""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(config.TUNNEL_CHECK_INTERVAL_SECONDS)
        if app_state.maintenance_active:
            continue
        try:
            await loop.run_in_executor(None, tunnels.check)
        except Exception:  # noqa: BLE001 — 檢查失敗不可讓背景工作停止
            logger.exception("✗ 外網通道檢查失敗")


async def _pickup_check_task() -> None:
    """發現被外部程式覆蓋的照片並暫停取件、補算舊照片的內容雜湊，以及重試沒有保存成功的停用。"""
    loop = asyncio.get_running_loop()
    more = False
    while True:
        await asyncio.sleep(1 if more else config.PICKUP_CHECK_INTERVAL_SECONDS)
        try:
            async with intake_gate.working():
                await loop.run_in_executor(None, pickup_access.retry_save)
                more = await loop.run_in_executor(None, pickup_access.check_photos, intake_gate.closed)
        except Exception:  # noqa: BLE001 — 檢查失敗不可讓背景工作停止
            more = False
            logger.exception("✗ 照片內容檢查失敗")


async def _pickup_expiry_task() -> None:
    """把到期的取件寫成已過期，並定期確認主機時間。有人取件時先發現到期，就立刻執行；拒絕取件不必等這裡。"""
    loop, found = asyncio.get_running_loop(), asyncio.Event()
    pickup_access.on_expired(lambda: loop.call_soon_threadsafe(found.set))
    try:
        while True:
            try:
                async with intake_gate.working():
                    expired = await loop.run_in_executor(None, pickup_access.check_expiry)
            except pickup_access.NotSavedError as exc:  # 已經拒絕取件；_pickup_check_task 會繼續試著保存
                logger.error("✗ 到期的取件沒有保存：%s", exc)
                expired = 1
            except Exception:  # noqa: BLE001 — 檢查失敗不可讓背景工作停止
                expired = 0
                logger.exception("✗ 取件期限檢查失敗")
            if expired:
                await realtime.manager.broadcast({"type": config.WS_MESSAGE_TYPE_PICKUP_CHANGED})
            try:
                await asyncio.wait_for(found.wait(), config.PICKUP_EXPIRY_INTERVAL_SECONDS)
                await asyncio.sleep(0.5)  # 同一批到期的照片合在一起寫
            except asyncio.TimeoutError:
                pass
            found.clear()
    finally:
        pickup_access.on_expired(lambda: None)  # 服務停止後事件迴圈已經關閉，不能再通知


def verify_line_in_background() -> None:
    """服務啟動與還原後確認 LINE 憑證是否有效；不等結果，連不到 LINE 也不影響服務。"""
    if line_bot.is_configured():
        asyncio.get_running_loop().run_in_executor(None, connection_settings.verify_line_bot)


def _process_rss_mb() -> Optional[float]:
    try:
        import psutil
        return round(psutil.Process().memory_info().rss / 1048576, 1)
    except ImportError:
        pass
    try:
        with open("/proc/self/statm") as f:
            return round(int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576, 1)
    except (OSError, ValueError, AttributeError):
        return None


async def _perf_sampler_task() -> None:
    """定期取樣 CPU / 記憶體 / 事件迴圈延遲，供後台效能面板顯示。"""
    last_cpu, last_wall = time.process_time(), time.monotonic()
    while True:
        await asyncio.sleep(config.PERF_SAMPLE_INTERVAL)
        now_cpu, now_wall = time.process_time(), time.monotonic()
        elapsed = max(now_wall - last_wall, 1e-6)
        perf_history.append({
            "ts": time.time(),
            "cpu": round((now_cpu - last_cpu) / elapsed * 100, 1),
            "rss_mb": _process_rss_mb(),
            "loop_lag_ms": round(max(elapsed - config.PERF_SAMPLE_INTERVAL, 0) * 1000, 1),
            "ws": len(realtime.manager.active_connections),
            "threads": threading.active_count(),
            "thumb_inflight": len(thumbnails.thumb_inflight),
        })
        last_cpu, last_wall = now_cpu, now_wall


def _validate_production_config() -> None:
    if not config.PRODUCTION_MODE:
        return
    parsed = urlsplit(config.PUBLIC_BASE_URL)
    if (
        not config.SECURE_COOKIES
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or any(character.isspace() for character in parsed.netloc)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("正式環境需要 SECURE_COOKIES=true 與有效的 HTTPS PUBLIC_BASE_URL")
    try:
        parsed.port
        workers = int(os.getenv("WEB_CONCURRENCY", "1"))
    except ValueError as exc:
        raise RuntimeError("正式環境 URL 的埠號或 WEB_CONCURRENCY 無效") from exc
    if workers != 1:
        raise RuntimeError("正式環境只支援單一 worker")


def _require_single_worker() -> None:
    """uvicorn 開了多個 worker 時，每一個都拒絕啟動，不會有一個留下來服務；uvicorn 主程序看到啟動失敗就會結束。

    看的是 uvicorn 實際採用的設定（包含 --workers、WEB_CONCURRENCY 與程式指定的），不是命令列文字。
    同一個程序裡任何一份多 worker 的設定都算，包含建立後沒有使用的；寧可誤擋，也不漏掉。其他伺服器或重複啟動由 storage 的使用權擋下。
    """
    workers = max((item.workers for item in gc.get_objects() if type(item) is UvicornConfig and not item.reload), default=1)
    if workers > 1:
        raise RuntimeError(
            f"設定了 {workers} 個 worker，服務沒有啟動。登入與防護狀態在單一程序的記憶體裡，只支援一個 worker："
            "請把 --workers 改成 1（或移除），並移除 WEB_CONCURRENCY 或設為 1"
        )


# 執行中的 Watchdog 與背景工作（/health/ready 檢查它們是否還活著）
incoming_observer: Any = None
cleanup_task: Optional["asyncio.Task[None]"] = None
perf_task: Optional["asyncio.Task[None]"] = None
_unfinished_tasks: Set["asyncio.Task[None]"] = set()  # 保留參照，執行到一半不會被回收


async def _handle_watched_photo(original_name: str) -> None:
    generation = intake_gate.generation()
    # 系統自己寫入的照片（後台上傳、自拍合成）寫入前已經檢查過
    if not photo_library.is_system_name(original_name) and not await photo_library.wait_until_readable(original_name):
        return
    received = await photo_library.receive(original_name, generation, lambda: pickup_access.same_arrival(arrivals(original_name)))
    if received is None:
        return
    filename, announced = received
    thumbnails.schedule_prewarm(filename)
    if announced:
        # 取件碼等於照片的下載權限，不寫進日誌
        logger.info(f"🎫 取件碼已指派: {filename}")


async def _take_in_unfinished(filenames: List[str]) -> None:
    try:
        for name in await photo_library.take_in_unfinished(filenames):
            thumbnails.schedule_prewarm(name)
            logger.info(f"🎫 取件碼已指派: {name}")
    except Exception as exc:  # noqa: BLE001 — 照片留在資料夾，下次啟動再處理
        logger.error("現有照片沒有發出取件碼，重新啟動服務後會再處理: %s", exc)


def finish_unfinished(filenames: List[str]) -> None:
    """處理 photo_library.take_in_existing() 留下的照片；在資料夾監聽啟動、恢復收件之後呼叫。"""
    if filenames:
        task = asyncio.get_running_loop().create_task(_take_in_unfinished(filenames))
        _unfinished_tasks.add(task)
        task.add_done_callback(_unfinished_tasks.discard)


def _note_arrival(filename: str, arrived: pickup_access.Arrival) -> None:
    """相機照片一出現就留下紀錄，之後服務重新啟動也知道它已經到達。系統自己寫入的照片在發碼之前記錄。"""
    if not photo_library.is_system_name(filename):
        pickup_access.note_arrival(filename, arrived)


def _forget_arrival(filename: str) -> None:
    """相機會重複使用檔名：處理完或放棄之後，同名的下一張照片和這次無關。改名之後的檔名不會重複，紀錄留到發碼成功。"""
    if not photo_library.is_system_name(filename):
        pickup_arrivals.forget([filename])


def start_incoming_watcher(loop: asyncio.AbstractEventLoop) -> None:
    global incoming_observer
    incoming_observer = start_watcher(
        config.INCOMING_DIR, _handle_watched_photo, loop, on_unsupported=photo_library.announce_unsupported,
        on_arrival=pickup_access.arrival, on_seen=_note_arrival, on_done=_forget_arrival,
    )


def stop_incoming_watcher() -> None:
    global incoming_observer
    observer, incoming_observer = incoming_observer, None
    if observer:
        observer.stop()
        observer.join()


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        _validate_production_config()
        _require_single_worker()
        # 之後才可以動到 storage；被強制結束時由作業系統釋放
        with storage_lock.hold_for_service(config.STORAGE_DIR):
            if notice := backup.recover_interrupted_restore(config.STORAGE_DIR):
                logger.warning("⚠ %s", notice)
            async with _running():
                yield
    except (storage_lock.StorageLockError, backup.InterruptedRestoreError) as exc:
        logger.error("✗ %s", exc)
        raise


@asynccontextmanager
async def _running():
    global cleanup_task, perf_task
    config.create_storage_dirs()
    app_state.runtime_settings.load(fresh=True)  # 載入模組時可能正在還原，取得使用權後再讀一次
    app_state.apply_runtime_settings()
    for warning in config.ENVIRONMENT_WARNINGS:
        logger.warning("⚠ 環境變數：%s", warning)
    pickup_access.before_private_dir()
    master_key.prepare()
    app_state.runtime_settings.save_record()  # 受保護資料夾準備好之後才能寫入
    auth.init(config.ACCOUNTS_FILE)
    try:
        app_state.backup_jobs.reset_work_dir()
    except (OSError, ValueError) as exc:
        if config.PRODUCTION_MODE:
            raise RuntimeError(f"備份工作目錄設定錯誤：{exc}") from exc
        logger.warning(f"⚠ 備份工作目錄無法使用：{exc}")
    if problem := backup.restore_location_problem(config.STORAGE_DIR):
        logger.warning(f"⚠ {problem}")
    thumbnails.sync_wm_font_cache()
    photo_stats.init()
    pickup_access.check_change_time()
    pickup_codes.load_photo_codes()
    unfinished = photo_library.take_in_existing()
    connection_settings.reload_line_bot()
    settings_files.check()
    verify_line_in_background()
    tunnels.load()
    loop = asyncio.get_running_loop()
    start_incoming_watcher(loop)
    cleanup_task = loop.create_task(_session_cleanup_task())
    perf_task = loop.create_task(_perf_sampler_task())
    tasks = [
        cleanup_task, perf_task,
        loop.create_task(_backup_housekeeping_task()), loop.create_task(_system_settings_watch_task()),
        loop.create_task(_tunnel_watch_task()), loop.create_task(_session_watch_task()),
        loop.create_task(_pickup_check_task()), loop.create_task(_pickup_expiry_task()),
    ]
    finish_unfinished(unfinished)
    logger.info("✓ 拍貼機服務啟動完成")
    yield
    for task in (*tasks, *_unfinished_tasks):
        task.cancel()
    if incoming_observer:
        stop_incoming_watcher()
        logger.info("🛑 資料夾監聽服務已安全關閉")
    tunnels.shutdown()
