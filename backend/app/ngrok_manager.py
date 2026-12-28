"""
ngrok 外網穿透管理模組
使用 pyngrok 建立/銷毀 HTTP 隧道，讓展場訪客可透過公網掃 QR Code 下載相片。
"""

import json
import os
import re
import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)

_tunnel = None
_start_lock = threading.Lock()  # 避免兩個人同時按啟動而建立兩條隧道
_session_lost = False  # agent 與 ngrok 的連線中斷（程序還在，agent 會自己重連）
_tunnel_options: dict = {}  # 建立隧道時送給 agent 的選項（即時更新 policy 時沿用）

# agent 日誌裡代表連線中斷與恢復的訊息
_SESSION_LOST_MESSAGES = ("starting reconnect loop", "failed to reconnect session", "heartbeat timeout")
_SESSION_RESTORED_MESSAGES = ("client session established", "tunnel session started")

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")

_STOP_WAIT_SECONDS = 5


def normalize_domain(raw: Optional[str]) -> Optional[str]:
    """正規化自訂網域（去除協定與路徑）；空字串回傳 None，格式不合法拋出 ValueError。"""
    value = (raw or "").strip().lower()
    if not value:
        return None
    value = re.sub(r"^https?://", "", value).split("/")[0]
    if not _DOMAIN_RE.match(value):
        raise ValueError("自訂網域格式不正確，例如 photo.example.com")
    return value


def domain_option_candidates(domain: str, pyngrok_config) -> list:
    """依 pyngrok 使用的 ngrok 本機 API 決定自訂網域欄位的嘗試順序。

    - pyngrok >= 8 預設 config_version="3"，走 /api/endpoints，欄位是 ``url``；
      若先送 ``domain``，agent 會在日誌記一筆
      "field domain not found in type config.Endpoint" 警告（無害但會誤導）。
    - 舊版 pyngrok（無 config_version 或為 "2"）走 /api/tunnels，欄位是 ``domain``，
      更舊的 agent 則是 ``hostname``。
    第一個候選即為正確欄位，其餘只在 agent 回報欄位不認得時才退而求其次。
    """
    url_opts = {"url": f"https://{domain}"}
    domain_opts = {"domain": domain}
    hostname_opts = {"hostname": domain}
    if str(getattr(pyngrok_config, "config_version", "2")) == "3":
        return [url_opts, domain_opts, hostname_opts]
    return [domain_opts, hostname_opts, url_opts]


def _on_agent_log(log) -> None:
    """pyngrok 每收到一行 agent 日誌就呼叫；斷線時程序還在，只能從日誌得知。"""
    global _session_lost
    message = str(getattr(log, "msg", None) or "")
    if any(text in message for text in _SESSION_RESTORED_MESSAGES):
        if _session_lost:
            logger.info("✓ ngrok 已重新連線")
        _session_lost = False
    elif any(text in message for text in _SESSION_LOST_MESSAGES):
        if not _session_lost:
            logger.warning("⚠ ngrok 連線中斷，正在自動重新連線")
        _session_lost = True


def start_tunnel(
    port: int = 8000,
    auth_token: Optional[str] = None,
    domain: Optional[str] = None,
    traffic_policy: Optional[dict] = None,
) -> str:
    """啟動 ngrok HTTP 隧道，回傳公開 URL。已啟動則直接回傳現有 URL。

    ``traffic_policy`` 是已解析的 Traffic Policy（dict），agent API 要求以 JSON 物件傳入。
    """
    with _start_lock:
        return _start_tunnel_locked(port, auth_token, domain, traffic_policy)


def _start_tunnel_locked(
    port: int, auth_token: Optional[str], domain: Optional[str], traffic_policy: Optional[dict],
) -> str:
    global _tunnel, _tunnel_options, _session_lost

    try:
        from pyngrok import ngrok, conf, exception as ngrok_exc
    except ImportError:
        raise RuntimeError("pyngrok 未安裝，請執行 pip install pyngrok")

    if _live_tunnel() is not None:
        return _tunnel.public_url

    resolved_token = auth_token or os.getenv("NGROK_AUTHTOKEN") or os.getenv("NGROK_AUTH_TOKEN")
    if resolved_token:
        conf.get_default().auth_token = resolved_token
    conf.get_default().log_event_callback = _on_agent_log
    _session_lost = False

    extra = {"traffic_policy": traffic_policy} if traffic_policy else {}
    try:
        if domain:
            last_error = None
            for opts in domain_option_candidates(domain, conf.get_default()):
                try:
                    _tunnel = ngrok.connect(port, "http", **opts, **extra)
                    _tunnel_options = dict(opts)
                    break
                except ngrok_exc.PyngrokNgrokError as e:
                    if "not found in type" not in str(e):
                        raise
                    last_error = e
            else:
                raise last_error
        else:
            _tunnel = ngrok.connect(port, "http", **extra)
            _tunnel_options = {}
        logger.info(f"✓ ngrok 隧道已啟動: {_tunnel.public_url}")
        if traffic_policy:
            logger.info("✓ ngrok Traffic Policy 已套用")
        return _tunnel.public_url
    except ngrok_exc.PyngrokError as e:
        _tunnel = None
        try:
            ngrok.kill()  # 不留下沒有隧道的 agent：下次啟動才會用新的 Token 與設定
        except Exception:
            pass
        raise RuntimeError(f"ngrok 啟動失敗: {_agent_error_detail(e)}") from e


def _agent_error_detail(error: Exception) -> str:
    """取出 agent 回應中的錯誤說明（例如 Traffic Policy 驗證失敗的原因）。"""
    message = str(error)
    body = getattr(error, "body", None)
    if not body:
        return message
    try:
        data = json.loads(body)
        details = data.get("details") or {}
        body = details.get("err") or data.get("msg") or body
    except (ValueError, AttributeError):
        pass
    body = str(body).strip()
    return body if body in message else f"{message}：{body}"


def update_traffic_policy(traffic_policy: Optional[dict]) -> None:
    """隧道執行中即時替換 Traffic Policy（agent API ``PUT /api/endpoints``）。

    agent 會以送出的內容「整個取代」endpoint，所以要帶上名稱、網址與 upstream；
    不帶 traffic_policy 即為移除。只支援 pyngrok config_version="3"（agent endpoints）。
    """
    try:
        from pyngrok import ngrok, exception as ngrok_exc
    except ImportError:
        raise RuntimeError("pyngrok 未安裝，請執行 pip install pyngrok")

    tunnel = _live_tunnel()
    if tunnel is None:
        raise RuntimeError("ngrok 隧道未啟動")
    config_version = str(getattr(getattr(tunnel, "pyngrok_config", None), "config_version", "2"))
    if config_version != "3" or not getattr(tunnel, "api_url", None) or not getattr(tunnel, "name", None):
        raise RuntimeError("目前的 pyngrok 不支援即時更新，請停止後重新啟動 ngrok 套用")

    body = dict(_tunnel_options)
    body["name"] = tunnel.name
    body["url"] = tunnel.public_url
    upstream = getattr(tunnel, "upstream", None)
    if upstream:
        body["upstream"] = upstream
    if traffic_policy:
        body["traffic_policy"] = traffic_policy
    try:
        ngrok.api_request(f"{tunnel.api_url}/api/endpoints", method="PUT", data=body,
                          timeout=tunnel.pyngrok_config.request_timeout)
    except ngrok_exc.PyngrokError as e:
        raise RuntimeError(f"ngrok 拒絕更新: {_agent_error_detail(e)}") from e
    logger.info("✓ ngrok Traffic Policy 已即時更新" if traffic_policy else "✓ ngrok Traffic Policy 已移除")


def _live_tunnel():
    """回傳目前的隧道；ngrok 程序已意外結束時清掉狀態並回傳 None。

    沒有這個檢查，後台會一直顯示「運行中」，QR Code 也會繼續用已失效的網址。
    """
    global _tunnel, _tunnel_options
    tunnel = _tunnel
    if tunnel is None:
        return None
    ngrok_path = getattr(getattr(tunnel, "pyngrok_config", None), "ngrok_path", None)
    if ngrok_path is None:
        return tunnel
    from pyngrok import process
    if process.is_process_running(ngrok_path):
        return tunnel
    logger.warning("ngrok 程序已結束，隧道不再可用")
    _tunnel = None
    _tunnel_options = {}
    return None


def stop_tunnel() -> bool:
    """關閉現有的 ngrok 隧道；回傳是否確認 ngrok 程序已經結束（沒有管理中的程序時無從確認）。"""
    global _tunnel, _tunnel_options
    _tunnel_options = {}

    try:
        from pyngrok import ngrok, process
    except ImportError:
        return False

    running = [item.proc for item in list(process._current_processes.values())]
    if _tunnel is not None:
        try:
            ngrok.disconnect(_tunnel.public_url)
        except Exception:
            pass
        _tunnel = None

    try:
        ngrok.kill()
    except Exception:
        pass

    try:
        for proc in running:
            proc.wait(timeout=_STOP_WAIT_SECONDS)
    except Exception:  # noqa: BLE001 — 包含等太久
        logger.exception("✗ 無法確認 ngrok 程序已經結束")
        return False
    if running:
        logger.info("🛑 ngrok 隧道已關閉")
    return bool(running)


def get_tunnel_url() -> Optional[str]:
    """回傳目前公開 HTTPS URL，未啟動則回傳 None。"""
    tunnel = _live_tunnel()
    if tunnel is None:
        return None
    url = tunnel.public_url
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def is_connected() -> bool:
    """隧道存在，且 agent 目前連得上 ngrok。"""
    return _live_tunnel() is not None and not _session_lost


def forget_token() -> None:
    """清除已載入記憶體的 Token（後台清除憑證與系統重置）。"""
    try:
        from pyngrok import conf
        conf.get_default().auth_token = None
    except Exception:
        pass


def is_active() -> bool:
    return _live_tunnel() is not None


def process_id() -> Optional[int]:
    tunnel = _live_tunnel()
    pyngrok_config = getattr(tunnel, "pyngrok_config", None)
    if pyngrok_config is None:
        return None
    from pyngrok import process
    # 程序剛好結束時不可呼叫 get_process()：它會再啟動一個
    running = process._current_processes.get(pyngrok_config.ngrok_path)
    return running.proc.pid if running is not None else None
