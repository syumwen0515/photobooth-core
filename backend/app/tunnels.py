"""外網通道（ngrok／Cloudflare Tunnel）的啟動、停止、狀態與自動恢復。

後台按下啟動後，記住「這個通道應該執行」（TUNNEL_STATE_FILE）；按停止才取消。服務重開或通道意外結束時，
由 lifecycle 的背景工作定時呼叫 check()，依 TUNNEL_RETRY_DELAYS_SECONDS 重新啟動，全部失敗後停止並在總覽警告。
程序還在但連線中斷時，ngrok 與 cloudflared 會自己重連，這裡只回報狀態，不重啟程序（重啟會換掉臨時網址）。
"""

import json
import logging
import os
import sys
import threading
import time
from typing import Any, Dict, Optional

from app import app_state, auth, cloudflared_manager, config, connection_settings, ngrok_manager, ngrok_policy
from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)

NGROK = "ngrok"
CLOUDFLARE = "cloudflare"
LABELS = {NGROK: "ngrok", CLOUDFLARE: "Cloudflare Tunnel"}


class TunnelError(RuntimeError):
    """訊息可直接顯示在後台；status 是對應的 HTTP 狀態碼。"""

    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.status = status


# 啟動或停止進行中時不接受另一個操作（後台與自動恢復共用）
_operation_lock = threading.Lock()
_operation: Optional[str] = None       # "starting" | "stopping"
_operation_provider: Optional[str] = None
_generation = 0                         # 重置或關閉服務時加一：進行中的啟動完成後要自己收掉

_wanted: Optional[str] = None           # 應該執行的通道
_port: Optional[int] = None
_last_url: Optional[str] = None
_url_changed = False                    # 自動恢復後網址換了：之前給客人的 QR code 已失效

_attempts = 0
_next_retry_at: Optional[float] = None  # time.monotonic()
_gave_up = False
_last_error: Optional[str] = None
_up_since: Optional[float] = None


# ── 記住應該執行的通道 ──────────────────────────────────────

def load() -> None:
    """服務啟動時讀取：上次停止服務時通道正在執行，就安排立刻恢復。"""
    global _wanted, _port, _last_url, _url_changed, _next_retry_at
    _reset_retry()
    _wanted = _port = _last_url = None
    _url_changed = False
    try:
        data = json.loads(config.TUNNEL_STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        logger.warning("⚠ 外網通道的執行紀錄無法讀取，不會自動恢復通道")
        return
    if not isinstance(data, dict) or data.get("provider") not in LABELS:
        return
    _wanted = data["provider"]
    port, url = data.get("port"), data.get("url")
    _port = _startup_port() or (port if isinstance(port, int) else None)
    _last_url = url if isinstance(url, str) else None
    _url_changed = data.get("url_changed") is True
    _next_retry_at = time.monotonic()
    logger.info(f"上次停止服務時 {LABELS[_wanted]} 正在執行，將自動恢復")


def save() -> None:
    try:
        if _wanted is None:
            config.TUNNEL_STATE_FILE.unlink(missing_ok=True)
        else:
            atomic_write_json(config.TUNNEL_STATE_FILE, {
                "provider": _wanted, "port": _port, "url": _last_url, "url_changed": _url_changed,
            }, indent=None)
    except OSError as exc:
        logger.warning(f"⚠ 外網通道的執行紀錄無法儲存，服務重開後不會自動恢復：{exc}")


def _startup_port() -> Optional[int]:
    """這次服務監聽的埠；還沒有人連進來時只能從啟動參數或 PORT 得知。"""
    args = sys.argv[1:]
    values = [arg.split("=", 1)[1] for arg in args if arg.startswith("--port=")]
    values += [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--port"]
    for value in (*values, os.getenv("PORT", "")):
        if value.isdigit():
            return int(value)
    return None


def _reset_retry() -> None:
    global _attempts, _next_retry_at, _gave_up, _last_error, _up_since
    _attempts, _next_retry_at, _gave_up, _last_error, _up_since = 0, None, False, None, None


# ── 啟動與停止 ──────────────────────────────────────────────

def _running(provider: str) -> bool:
    return ngrok_manager.is_active() if provider == NGROK else cloudflared_manager.is_running()


def _connected(provider: str) -> bool:
    return ngrok_manager.is_connected() if provider == NGROK else cloudflared_manager.is_active()


def _begin(operation: str, provider: str) -> None:
    global _operation, _operation_provider
    if not _operation_lock.acquire(blocking=False):
        raise TunnelError("外網通道正在啟動或停止，請等它完成再操作", 409)
    _operation, _operation_provider = operation, provider


def _end() -> None:
    global _operation, _operation_provider
    _operation = _operation_provider = None
    _operation_lock.release()


def _launch(provider: str, port: int) -> Optional[str]:
    """依目前儲存的設定啟動通道，回傳公開網址（具名通道可能取不到）。"""
    other = CLOUDFLARE if provider == NGROK else NGROK
    if _running(other):
        raise TunnelError(f"{LABELS[other]} 執行中，請先停止再啟動 {LABELS[provider]}", 409)
    generation = _generation
    if provider == NGROK:
        token = connection_settings.load_ngrok_token()
        if token is None:
            raise TunnelError("請先設定 ngrok Auth Token，或透過環境變數 NGROK_AUTHTOKEN 注入", 400)
        try:
            policy = ngrok_policy.load_policy(config.NGROK_TRAFFIC_POLICY_FILE)
        except ngrok_policy.PolicyValidationError as exc:
            # 不在防護規則壞掉時默默以「沒有防護」啟動
            raise TunnelError(f"ngrok Traffic Policy 有誤，請先修正：{exc}", 400) from exc
        try:
            url = ngrok_manager.start_tunnel(port, token, connection_settings.load_ngrok_domain(), policy)
        except RuntimeError as exc:
            raise TunnelError(str(exc)) from exc
    else:
        mode, token, hostname = connection_settings.cloudflare_settings()
        if mode == "token" and token is None:
            raise TunnelError("請先設定 Tunnel Token，或透過環境變數 CLOUDFLARE_TUNNEL_TOKEN 注入", 400)
        try:
            url = cloudflared_manager.start(port, mode, token, hostname, config.CLOUDFLARED_BIN_DIR)["public_url"]
        except cloudflared_manager.CloudflaredError as exc:
            raise TunnelError(str(exc)) from exc
    if generation != _generation:
        _stop_process(provider)
        raise TunnelError("啟動已取消", 409)
    return url


def _stop_process(provider: str) -> None:
    if provider == NGROK:
        ngrok_manager.stop_tunnel()
    else:
        cloudflared_manager.stop()


def start(provider: str, port: int, permit: Optional[auth.Permit]) -> Optional[str]:
    """後台按下啟動（同步，可能需要數十秒）；成功後記住要保持執行。

    permit 在啟動前與啟動後各確認一次：啟動途中登出、被撤銷或授權過期時，剛啟動的通道會停掉，也不會被記住。
    """
    def remember() -> None:
        global _wanted, _port, _last_url, _url_changed, _up_since
        _reset_retry()
        _wanted, _port, _last_url, _url_changed, _up_since = provider, port, url, False, time.monotonic()
        save()

    _begin("starting", provider)
    try:
        auth.commit(permit, lambda: None)
        already_running = _running(provider)
        url = _launch(provider, port)
        try:
            auth.commit(permit, remember)
        except Exception:
            if not already_running:
                _stop_process(provider)
            raise
        return url
    finally:
        _end()


def stop(provider: str) -> None:
    """後台按下停止：不再自動恢復。"""
    _begin("stopping", provider)
    try:
        _forget_wanted(provider)
        _stop_process(provider)
    finally:
        _end()


def _forget_wanted(provider: str) -> None:
    global _wanted, _last_url, _url_changed
    if _wanted == provider:
        _wanted = _last_url = None
        _url_changed = False
        _reset_retry()
        save()


def forget(provider: str) -> None:
    """系統重置：不等進行中的操作，直接停止並取消自動恢復。"""
    global _generation
    _generation += 1
    _forget_wanted(provider)
    save()  # 沒有應該執行的通道時會刪除紀錄檔
    if _running(provider):
        _stop_process(provider)


def shutdown() -> None:
    """服務關閉：停掉通道，但保留紀錄，下次啟動時恢復。"""
    global _generation
    _generation += 1
    for provider in LABELS:
        if _running(provider):
            _stop_process(provider)


def in_use(provider: str) -> bool:
    """正在執行、啟動中或等待自動恢復；這時不能清除它的憑證。"""
    return _wanted == provider or _operation_provider == provider or _running(provider)


# ── 自動恢復 ────────────────────────────────────────────────

def check() -> None:
    """背景工作定時呼叫（同步）：確認應該執行的通道還在，不在就依間隔重新啟動。"""
    global _next_retry_at, _attempts, _up_since, _last_error
    provider = _wanted
    if provider is None or _operation_lock.locked():
        return
    now = time.monotonic()
    if _running(provider):
        if provider == CLOUDFLARE:
            cloudflared_manager.refresh_connection()
        if _up_since is None:
            _up_since = now
        elif _attempts and now - _up_since >= config.TUNNEL_STABLE_SECONDS:
            _attempts = 0
        return
    _up_since = None
    if _gave_up:
        return
    if _next_retry_at is None:
        delay = config.TUNNEL_RETRY_DELAYS_SECONDS[min(_attempts, len(config.TUNNEL_RETRY_DELAYS_SECONDS) - 1)]
        _next_retry_at = now + delay
        if provider == CLOUDFLARE:
            _last_error = cloudflared_manager.status()["last_error"]
        logger.warning(f"⚠ {LABELS[provider]} 意外中斷，{delay} 秒後自動重新啟動")
        return
    if now >= _next_retry_at:
        _recover(provider)


def _recover(provider: str) -> None:
    global _attempts, _next_retry_at, _gave_up, _last_error, _last_url, _url_changed, _up_since
    try:
        _begin("starting", provider)
    except TunnelError:
        return
    try:
        if _wanted != provider:
            return
        _attempts += 1
        try:
            url = _launch(provider, _port or config.NGROK_DEFAULT_PORT)
        except TunnelError as exc:
            if _wanted != provider:
                return
            _last_error = str(exc)
            if _attempts >= len(config.TUNNEL_RETRY_DELAYS_SECONDS):
                _gave_up, _next_retry_at = True, None
                logger.error(f"✗ {LABELS[provider]} 自動重試 {_attempts} 次都失敗，已停止重試：{exc}")
                return
            delay = config.TUNNEL_RETRY_DELAYS_SECONDS[_attempts]
            _next_retry_at = time.monotonic() + delay
            logger.warning(f"⚠ {LABELS[provider]} 第 {_attempts} 次自動重試失敗，{delay} 秒後再試：{exc}")
            return
        _next_retry_at, _last_error, _up_since = None, None, time.monotonic()
        if url and _last_url and url != _last_url:
            _url_changed = True
            logger.warning(f"⚠ {LABELS[provider]} 恢復後網址改變，之前的 QR code 與 LINE Webhook 網址已失效")
        _last_url = url or _last_url
        save()
        logger.info(f"✓ {LABELS[provider]} 已自動恢復")
    finally:
        _end()


# ── 狀態 ────────────────────────────────────────────────────

def _is_temporary(provider: str) -> bool:
    """沒有固定網域：重新啟動後網址可能改變。"""
    if provider == NGROK:
        return connection_settings.load_ngrok_domain() is None
    return connection_settings.cloudflare_settings()[0] == "quick"


def status() -> Dict[str, Any]:
    """後台定時查詢用；只讀記憶體與設定檔，不連網。"""
    running = next((provider for provider in LABELS if _running(provider)), None)
    operation, operation_provider = _operation, _operation_provider
    provider = operation_provider or running or _wanted
    if operation:
        state = operation
    elif running:
        state = "running" if _connected(running) else "reconnecting"
    elif _wanted is None:
        state = "stopped"
    else:
        state = "failed" if _gave_up else "retrying"
    next_retry_at = _next_retry_at
    return {
        "provider": provider,
        "state": state,
        "public_url": connection_settings.active_tunnel_url() if state in ("running", "reconnecting") else None,
        "public_base_url": connection_settings.get_public_base_url(),
        "temporary": state in ("running", "reconnecting") and _is_temporary(provider),
        "url_changed": _url_changed,
        "attempt": _attempts,
        "max_attempts": len(config.TUNNEL_RETRY_DELAYS_SECONDS),
        "retry_in": max(0, round(next_retry_at - time.monotonic())) if state == "retrying" and next_retry_at else None,
        "last_error": app_state.log_redactor.hide_known_secrets(_last_error) if _last_error else None,
        "checked_at": time.time(),
    }
