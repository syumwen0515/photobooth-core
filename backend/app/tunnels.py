"""外網通道（ngrok／Cloudflare Tunnel）的啟動、停止、狀態與自動恢復。

admin 按下啟動後，記住「這個通道應該執行」以及核准當時的設定（TUNNEL_STATE_FILE_NAME）；按停止才取消。
服務重開或通道意外結束時，由 lifecycle 的背景工作定時呼叫 check()，依 TUNNEL_RETRY_DELAYS_SECONDS 重新啟動，
全部失敗後停止並在總覽警告。程序還在但連線中斷時，ngrok 與 cloudflared 會自己重連，這裡只回報狀態，
不重啟程序（重啟會換掉臨時網址）。

自動恢復沒有人在場，所以只在下列條件都成立時才啟動：核准的紀錄還在；憑證、網域、埠與後台存取限制和核准時
相同（改過就失效，改回來也要重新按啟動）；帳號、兩步驟驗證與設定檔正常；本機服務有回應。
每次自動恢復的結果都寫進操作紀錄。

停止必須改掉磁碟上的紀錄，重開後才不會再啟動。寫不進去時依序補救：在另一個資料夾註明這次授權已經結束
（TUNNEL_REVOKED_FILE）、每 5 秒再試、關閉服務時再試、自動恢復前先確認紀錄可以寫入。全部都失敗，而磁碟又在
重開後恢復正常時，無法分辨「執行中斷電」和「停止後重開」，仍可能啟動；這時不會說已經停止成功，後台持續警告。
"""

import errno
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from typing import Any, Dict, FrozenSet, Optional

from app import (
    app_state, auth, cloudflared_manager, config, connection_settings, errors, mfa_accounts, ngrok_manager, ngrok_policy,
    persistence, private_dir,
)

logger = logging.getLogger(__name__)

NGROK = "ngrok"
CLOUDFLARE = "cloudflare"
LABELS = {NGROK: "ngrok", CLOUDFLARE: "Cloudflare Tunnel"}
_APPROVAL_FORMAT = {"salt": re.compile(r"[0-9a-f]{32}"), "digest": re.compile(r"[0-9a-f]{64}")}
_STATE_LABEL = "外網通道的執行紀錄"


_UNKNOWN = "*"
_DISK_PROBLEMS = {
    "disk_full": "磁碟空間不足", "read_only": "檔案系統是唯讀的", "permission": "沒有寫入權限",
    "folder": "受保護資料夾有問題", "disk_error": "磁碟讀寫失敗",
}
# 啟動服務時就知道不能自動恢復的原因（settings 是執行中設定改變，紀錄會保留這個原因）
_BLOCKED = {
    "damaged": "執行紀錄的內容損壞", "unreadable": "執行紀錄無法讀取", "unconfirmed": "無法確認啟動授權是否已經結束",
    "settings": "設定在啟動之後改變", "no_approval": "沒有 admin 的啟動授權",
}
CLEAN_RESTART, CRASHED, DISCONNECTED = "服務重新啟動", "服務或主機異常終止", "通道中斷"


class TunnelError(RuntimeError):
    """訊息可直接顯示在後台；status 是對應的 HTTP 狀態碼。"""

    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.status = status


# 啟動或停止進行中時不接受另一個操作（後台與自動恢復共用）
_operation_lock = threading.Lock()
_operation: Optional[str] = None       # "starting" | "stopping"
_operation_provider: Optional[str] = None
_approval_lock = threading.RLock()      # 更換、結束與儲存啟動授權；在 auth.revocations 之內取得
_settings_version = 0                   # 通道或存取設定每儲存一次加一：啟動途中改過就不算核准
_compare_failed = False                 # 無法和核准時的設定比對；只記一次日誌
_unsaved = False                        # 執行紀錄沒有寫進磁碟，check() 會再試
_save_problem: Optional[str] = None     # 寫不進去的原因，見 _DISK_PROBLEMS
_on_disk: FrozenSet[str] = frozenset()  # 磁碟上可能是哪幾次授權（salt）：寫入失敗時新舊都有可能；讀不出來時是 _UNKNOWN
_revoked = False                        # 磁碟上的舊授權已經在 TUNNEL_REVOKED_FILE 註明結束
_blocked: Optional[str] = None          # 不自動恢復的原因，見 _BLOCKED
_closing = False                        # 正常關閉服務；沒有這個記號就是當掉、被強制結束或斷電
_down_because = ""                      # 這次為什麼需要恢復，寫進操作紀錄
_generation = 0                         # 重置或關閉服務時加一：進行中的啟動完成後要自己收掉

_wanted: Optional[str] = None           # 應該執行的通道
_approval: Optional[Dict[str, str]] = None  # admin 核准啟動時的設定指紋；None 代表不可自動啟動
_launched: Optional[Dict[str, Any]] = None  # 執行中的通道啟動時使用的連線設定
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
    """服務啟動時讀取：上次停止服務時通道正在執行，就安排立刻恢復。無法確認授權仍然有效時不恢復。"""
    global _wanted, _port, _last_url, _url_changed, _next_retry_at, _approval, _unsaved, _save_problem
    global _on_disk, _revoked, _blocked, _closing, _down_because
    _reset_retry()
    _unsaved = _revoked = _closing = _url_changed = False
    _wanted = _port = _last_url = _approval = _save_problem = _blocked = None
    _on_disk = frozenset()
    _down_because = ""
    try:
        raw = private_dir.read_file(config.TUNNEL_STATE_FILE_NAME, _STATE_LABEL)
        legacy = raw is None and config.TUNNEL_STATE_LEGACY_FILE.exists()
        if legacy:
            raw = config.TUNNEL_STATE_LEGACY_FILE.read_bytes()
    except (OSError, private_dir.PrivateDirError) as exc:
        _on_disk = frozenset([_UNKNOWN])
        _block("unreadable", errors.public_error(exc))
        return
    if raw is None:
        return
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("provider") not in list(LABELS):  # list：內容可能是任何型別
            raise ValueError("內容格式不正確")
    except (ValueError, RecursionError) as exc:
        _on_disk = frozenset([_UNKNOWN])
        _block("damaged", errors.public_error(exc))
        return
    approval = None if legacy else data.get("approval")
    if isinstance(approval, dict) and all(
        isinstance(approval.get(key), str) and pattern.fullmatch(approval[key]) for key, pattern in _APPROVAL_FORMAT.items()
    ):
        approval = {key: approval[key] for key in _APPROVAL_FORMAT}
        _on_disk = frozenset([approval["salt"]])
        ended = _ended_elsewhere(approval["salt"])
        if ended == "stopped":
            logger.warning("⚠ %s 上次已經停止，但當時紀錄無法更新；依備用紀錄維持停止", LABELS[data["provider"]])
            save()
            return
        if ended:
            approval = None
    else:
        approval = ended = None
    _wanted, _approval = data["provider"], approval
    port, url = data.get("port"), data.get("url")
    _port = _startup_port() or (port if isinstance(port, int) else None)
    _last_url = url if isinstance(url, str) else None
    _url_changed = data.get("url_changed") is True
    if _approval is None:
        _block(ended or ("settings" if data.get("ended") == "settings" else "no_approval"))
        return
    _down_because = CLEAN_RESTART if data.get("closed") is True else CRASHED
    _next_retry_at = time.monotonic()
    logger.info(f"上次停止服務時 {LABELS[_wanted]} 正在執行，將自動恢復（{_down_because}）")


def _block(reason: str, detail: str = "") -> None:
    """服務啟動時發現不能自動恢復：總覽顯示原因，無法確認授權的情況也寫入操作紀錄。"""
    global _blocked
    _blocked = reason
    text = _BLOCKED[reason] + (f"：{detail}" if detail else "")
    label = LABELS.get(_wanted or "", "外網通道")
    logger.warning("⚠ %s 不會自動恢復（%s）；需要時請由 admin 重新啟動", label, text)
    if reason in ("damaged", "unreadable", "unconfirmed"):  # 其他原因在授權結束的當下已經記過
        _audit("tunnel/blocked", 200, provider=label, reason=text)


def _ended_elsewhere(salt: str) -> Optional[str]:
    """這次授權是否已經在備用紀錄註明結束；備用紀錄讀不出來時不當成有效。"""
    try:
        data = json.loads(config.TUNNEL_REVOKED_FILE.read_bytes())
        approvals, reason = data["approvals"], data["reason"]
        if reason not in ("stopped", "settings") or not isinstance(approvals, list) or not approvals or not all(
            item == _UNKNOWN or _APPROVAL_FORMAT["salt"].fullmatch(item) for item in approvals
        ):
            return "unconfirmed"
        return reason if salt in approvals or _UNKNOWN in approvals else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return "unconfirmed"


def save() -> None:
    """寫入執行紀錄。失敗時磁碟上還是舊的紀錄，後台持續警告，check() 會再試到成功。"""
    global _unsaved, _save_problem, _on_disk, _revoked
    try:
        config.TUNNEL_STATE_LEGACY_FILE.unlink(missing_ok=True)  # 含還原舊備份帶回來的；留著也不會據此啟動
    except OSError as exc:
        logger.warning("⚠ 舊版的外網通道紀錄無法刪除：%s", exc)
    with _approval_lock:
        current = _approval["salt"] if _approval else None
        try:
            if _wanted is None:
                private_dir.delete_file(config.TUNNEL_STATE_FILE_NAME)
            else:
                private_dir.replace_file(config.TUNNEL_STATE_FILE_NAME, json.dumps({
                    "provider": _wanted, "port": _port, "url": _last_url, "url_changed": _url_changed, "approval": _approval,
                    "ended": _blocked, "closed": _closing,
                }).encode("utf-8"), _STATE_LABEL)
        except (OSError, private_dir.PrivateDirError) as exc:
            if not _unsaved:
                logger.warning("⚠ 外網通道的執行紀錄無法儲存，服務重開後的自動恢復可能不正確：%s", exc)
            _unsaved, _save_problem = True, _disk_problem(exc)
            if current:  # 可能已經換成新的，只是最後一步失敗
                _on_disk |= {current}
            ended = _on_disk - {current}
            if _wanted is None and not ended:  # 磁碟上沒有任何授權，沒有要改掉的紀錄
                _unsaved, _save_problem, _revoked = False, None, False
                return
            _revoked = bool(ended) and _note_revoked(ended)
        else:
            _unsaved, _save_problem, _on_disk, _revoked = False, None, frozenset([current] if current else []), False
            try:
                config.TUNNEL_REVOKED_FILE.unlink(missing_ok=True)
            except OSError as exc:  # 註明的是舊授權，留著不影響新的
                logger.warning("⚠ 外網通道的備用紀錄無法刪除：%s", exc)


def _note_revoked(approvals: FrozenSet[str]) -> bool:
    try:
        persistence.atomic_write_json(config.TUNNEL_REVOKED_FILE, {
            "approvals": sorted(approvals), "reason": "stopped" if _wanted is None else "settings",
        })
        persistence.sync_dir(config.TUNNEL_REVOKED_FILE.parent)
        return True
    except OSError as exc:
        if not _revoked:
            logger.error("✗ 外網通道的停止紀錄在兩個位置都無法寫入，服務重開後可能會再次啟動：%s", exc)
        return False


def _disk_problem(exc: BaseException) -> str:
    cause: Optional[BaseException] = exc
    while cause is not None and not isinstance(cause, OSError):
        cause = cause.__cause__
    if cause is None:
        return "folder"
    if cause.errno in (errno.ENOSPC, errno.EDQUOT):
        return "disk_full"
    if cause.errno == errno.EROFS or getattr(cause, "winerror", None) == 19:  # ERROR_WRITE_PROTECT
        return "read_only"
    return "permission" if cause.errno in (errno.EACCES, errno.EPERM) else "disk_error"


def record_problem() -> Optional[str]:
    """停止後紀錄仍沒有寫進磁碟時的說明；已經寫入時回傳 None。"""
    if not _unsaved:
        return None
    reason = f"停止的紀錄無法寫入磁碟（{_DISK_PROBLEMS[_save_problem or 'disk_error']}）"
    if _stop_is_certain():
        return f"{reason}，已改記在日誌資料夾的 {config.TUNNEL_REVOKED_FILE.name}；這個檔案還在、LOG_DIR 也沒有更換時，服務重開後不會自動啟動。請檢查受保護資料夾與磁碟"
    return (
        f"{reason}；在恢復正常之前，服務或主機重開後可能會再次啟動。系統會繼續重試，請檢查受保護資料夾與磁碟空間。"
        "必須立刻重開時，請先到 ngrok 或 Cloudflare 的網站停用這個 Token"
    )


def _stop_is_certain() -> bool:
    """寫不進原本的位置，但已經確實寫進備用位置。通道執行中時不算：這時要提醒的是它可能不會自動恢復。"""
    return _revoked and _approval is None


def _startup_port() -> Optional[int]:
    """這次服務監聽的埠；還沒有人連進來時只能從啟動參數或 PORT 得知。"""
    args = sys.argv[1:]
    values = [arg.split("=", 1)[1] for arg in args if arg.startswith("--port=")]
    values += [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--port"]
    for value in (*values, os.getenv("PORT", "")):
        if value.isdigit():
            return int(value)
    return None


# ── 啟動授權 ────────────────────────────────────────────────

def _connection(provider: str, port: Optional[int]) -> Dict[str, Any]:
    """決定通道連到哪裡、用誰的身分連線的設定。"""
    if provider == NGROK:
        return {"provider": provider, "port": port, "token": connection_settings.load_ngrok_token(),
                "domain": connection_settings.load_ngrok_domain()}
    mode, token, hostname = connection_settings.cloudflare_settings()
    return {"provider": provider, "port": port, "mode": mode, "token": token, "hostname": hostname}


def _digest(salt: str, provider: str, port: Optional[int]) -> str:
    """核准的內容：連線設定，加上決定誰能從外面進入後台的設定。只留指紋，不保存 Token。"""
    content = {
        "connection": _connection(provider, port),
        "policy": ngrok_policy.load_policy_text(config.NGROK_TRAFFIC_POLICY_FILE) if provider == NGROK else "",
        "access": {key: app_state.setting(key) for key in config.SYSTEM_ACCESS_SETTING_KEYS},
        "deployment": [config.PRODUCTION_MODE, config.SECURE_COOKIES, sorted(map(str, config.TRUSTED_PROXY_IPS))],
    }
    return hmac.new(salt.encode("ascii"), json.dumps(content, sort_keys=True, default=str).encode("utf-8"), hashlib.sha256).hexdigest()


def _approve(provider: str, port: int) -> Dict[str, str]:
    salt = secrets.token_hex(16)
    return {"salt": salt, "digest": _digest(salt, provider, port)}


def _still_approved(approval: Optional[Dict[str, str]], provider: str, port: Optional[int]) -> bool:
    return approval is not None and hmac.compare_digest(approval["digest"], _digest(approval["salt"], provider, port))


def _audit(route: str, status: int, **detail: Any) -> None:
    app_state.audit_log.record(
        actor="(系統)", ip="", method="AUTO", path="", route=route, action=config.AUDIT_ACTION_LABELS[("AUTO", route)][0],
        status=status, detail=detail,
    )


def _end_approval(provider: str, ended: Dict[str, str]) -> None:
    """設定和核准時不同：不再自動啟動，改回來也要由 admin 重新確認。執行中的通道不中斷。"""
    global _approval, _blocked
    with _approval_lock:
        if _approval is not ended:  # 檢查期間 admin 剛好重新確認，或已經按了停止
            return
        _reset_retry()
        _approval, _blocked = None, "settings"
        save()
    logger.warning("⚠ %s 的憑證、網域、埠或後台存取設定在啟動之後改變，不會再自動恢復；請由 admin 重新確認", LABELS[provider])
    _audit("tunnel/approval", 200, provider=LABELS[provider], reason="設定改變")


def settings_saved() -> None:
    """通道或存取設定寫入後，在同一個提交點呼叫：和核准時不同就立刻失效。

    只靠 check() 定時比對的話，兩次檢查之間改掉又改回來不會被發現。主機上的指令改設定仍由 check() 處理。
    """
    global _settings_version
    with _approval_lock:
        _settings_version += 1
        provider, approval = _wanted, _approval
        if provider is None or approval is None:
            return
        try:
            approved = _still_approved(approval, provider, _port)
        except Exception:  # noqa: BLE001 — 無法確認就當作改變了
            logger.exception("外網通道的設定無法和核准時比對")
            approved = False
        if not approved:
            _end_approval(provider, approval)


def _unsafe_reason(port: int) -> Optional[str]:
    """沒有人在場時不可對外開放的狀況；訊息會顯示在後台，不含秘密。"""
    damaged = set(persistence.damaged_files()) & {
        path.name for path in (config.SYSTEM_SETTINGS_FILE, config.NGROK_CONFIG_FILE, config.CLOUDFLARE_CONFIG_FILE)
    }
    if damaged:
        return f"設定檔損壞（{'、'.join(sorted(damaged))}），存取限制可能沒有生效"
    if app_state.runtime_settings.problem is not None:
        return app_state.runtime_settings.problem_text()
    try:
        if not mfa_accounts.is_enabled(config.SUPER_ADMIN_USERNAME):
            return "admin 還沒有開啟兩步驟驗證"
    except auth.AccountsUnavailableError:
        return "帳號資料無法讀取"
    if mfa_accounts.storage_problem() or mfa_accounts.key_problem():
        return "兩步驟驗證的主金鑰無法使用"
    if not _service_responds(port):
        return f"本機服務沒有在埠 {port} 回應"
    return None


def _service_responds(port: int) -> bool:
    """通道會把流量轉到這個埠；確認在聽的是這個服務，不是別的程式。"""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=config.TUNNEL_PROBE_TIMEOUT_SECONDS)
    try:
        connection.request("GET", config.HEALTH_LIVE_ROUTE)
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read(1024)) == {"status": "live"}
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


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
    """依目前儲存的設定啟動通道，回傳公開網址（具名通道可能取不到）。已經在執行時只回傳網址。"""
    global _launched
    connection = _connection(provider, port)
    already_running = _running(provider)
    if already_running and _launched is not None and _launched != connection:
        raise TunnelError(f"{LABELS[provider]} 的設定已經改變，執行中的還是舊設定；請先停止再啟動", 409)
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
        if already_running:  # 重新確認：先前可能只存檔、沒有套用成功，核准之前要確定執行中的是目前的規則
            try:
                ngrok_manager.update_traffic_policy(policy)
            except RuntimeError as exc:
                raise TunnelError(
                    "目前的防護規則無法套用到執行中的 ngrok，請先停止再啟動："
                    f"{app_state.log_redactor.hide_known_secrets(str(exc))}", 409) from exc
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
    if not already_running:
        _launched = connection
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
        global _wanted, _port, _last_url, _url_changed, _up_since, _approval, _blocked
        with _approval_lock:
            if generation != _generation:  # 等待提交時系統重置或服務關閉
                raise TunnelError("啟動已取消", 409)
            _reset_retry()
            _wanted, _port, _last_url, _url_changed, _up_since = provider, port, url, False, time.monotonic()
            _approval = approval if version == _settings_version else None
            _blocked = None if _approval else "settings"
            save()

    if app_state.runtime_settings.restricted:
        raise TunnelError(f"{app_state.runtime_settings.problem_text()}，無法確認後台的存取限制，不能啟動對外通道", 409)
    _begin("starting", provider)
    generation = _generation
    try:
        auth.commit(permit, lambda: None)
        already_running = _running(provider)
        version = _settings_version
        approval = _approve(provider, port)  # 啟動途中改了設定時，核准的仍是啟動前的設定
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
    """後台按下停止：不再自動恢復。紀錄寫不進磁碟時仍會停止通道，但要讓操作的人知道。"""
    _begin("stopping", provider)
    try:
        _forget_wanted(provider)
        _stop_process(provider)
        if problem := record_problem():
            raise TunnelError(f"{LABELS[provider]} 已停止，但{problem}")
    finally:
        _end()


def _forget_wanted(provider: str) -> None:
    global _wanted, _last_url, _url_changed, _approval, _blocked
    with _approval_lock:
        if _wanted in (provider, None):  # None：紀錄可能讀不出來，但磁碟上還有舊的授權，按停止就要清掉
            _wanted = _last_url = _approval = _blocked = None
            _url_changed = False
            _reset_retry()
            save()
        elif _unsaved:
            save()


def forget(provider: str) -> None:
    """系統重置：不等進行中的操作，直接停止並取消自動恢復。"""
    global _generation
    with _approval_lock:  # 和 remember() 互斥：進行中的啟動不可在這之後又寫回授權
        _generation += 1
        _forget_wanted(provider)
    save()  # 沒有應該執行的通道時會刪除紀錄檔
    if _running(provider):
        _stop_process(provider)


def shutdown() -> None:
    """服務關閉：停掉通道，但保留紀錄，下次啟動時恢復。"""
    global _generation, _closing
    _generation += 1
    for provider in LABELS:
        if _running(provider):
            _stop_process(provider)
    with _approval_lock:
        if _wanted is not None or _unsaved:  # 註明是正常關閉；之前沒有寫成功的停止紀錄也再試一次
            _closing = True
            save()


def in_use(provider: str) -> bool:
    """正在執行、啟動中或等待自動恢復；這時不能清除它的憑證。"""
    return _wanted == provider or _operation_provider == provider or _running(provider)


# ── 自動恢復 ────────────────────────────────────────────────

def check() -> None:
    """背景工作定時呼叫（同步）：確認應該執行的通道還在，不在就依間隔重新啟動。"""
    global _next_retry_at, _attempts, _up_since, _last_error, _compare_failed, _down_because
    if _unsaved:
        save()
    provider = _wanted
    if provider is None or _operation_lock.locked():
        return
    approval = _approval
    try:
        if approval is not None and not _still_approved(approval, provider, _port):
            _end_approval(provider, approval)
        _compare_failed = False
    except Exception:  # noqa: BLE001 — 中斷時由 _recover() 計入失敗次數；執行中的不受影響
        if not _compare_failed:
            logger.exception("✗ 無法確認 %s 的設定是否和啟動時相同，確認之前不會自動恢復", LABELS[provider])
        _compare_failed = True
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
    if _gave_up or _approval is None:
        return
    if _next_retry_at is None:
        delay = config.TUNNEL_RETRY_DELAYS_SECONDS[min(_attempts, len(config.TUNNEL_RETRY_DELAYS_SECONDS) - 1)]
        _next_retry_at, _down_because = now + delay, DISCONNECTED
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
        approval, port = _approval, _port or config.NGROK_DEFAULT_PORT
        if _wanted != provider or approval is None:
            return
        _attempts += 1

        def approved() -> bool:  # 改掉又改回來時指紋相同，但授權已經換掉或結束
            return _approval is approval and _still_approved(approval, provider, _port)

        try:
            if reason := _unsafe_reason(port):
                raise TunnelError(f"啟動前的檢查沒有通過：{reason}")
            save()  # 紀錄不能寫入時，之前的停止可能也沒有寫進去；而且啟動後按停止也留不下紀錄
            if _unsaved:
                raise TunnelError(f"啟動前的檢查沒有通過：執行紀錄無法寫入（{_DISK_PROBLEMS[_save_problem or 'disk_error']}）")
            if not approved():  # 檢查途中改了設定
                _end_approval(provider, approval)
                return
            url = _launch(provider, port)
            confirmed = False
            try:
                confirmed = approved()  # 啟動途中改了設定
            finally:
                if not confirmed:  # 包含無法確認而拋出例外
                    _stop_process(provider)
            if not confirmed:
                _end_approval(provider, approval)
                return
        except Exception as error:  # noqa: BLE001 — 任何失敗都要計入重試次數並留下紀錄
            if not isinstance(error, TunnelError):
                logger.exception("✗ %s 自動恢復時發生錯誤", LABELS[provider])
            if _wanted != provider:
                return
            exc = str(error) if isinstance(error, TunnelError) else errors.public_error(error)
            _last_error = exc
            _audit("tunnel/recover", 500, provider=LABELS[provider], attempt=_attempts, after=_down_because,
                   reason=app_state.log_redactor.hide_known_secrets(exc))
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
        _audit("tunnel/recover", 200, provider=LABELS[provider], attempt=_attempts, after=_down_because,
               url_changed=_url_changed)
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
    elif _approval is None:
        state = "unapproved"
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
        "unsaved": _unsaved,
        "save_problem": _save_problem,
        "record_certain": _stop_is_certain(),
        "blocked": _blocked,
        "auto_recover": _wanted is not None and _approval is not None,
        "attempt": _attempts,
        "max_attempts": len(config.TUNNEL_RETRY_DELAYS_SECONDS),
        "retry_in": max(0, round(next_retry_at - time.monotonic())) if state == "retrying" and next_retry_at else None,
        "last_error": app_state.log_redactor.hide_known_secrets(_last_error) if _last_error else None,
        "checked_at": time.time(),
    }
