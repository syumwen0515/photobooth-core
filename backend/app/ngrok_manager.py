"""
ngrok 外網穿透管理模組
使用 pyngrok 建立/銷毀 HTTP 隧道，讓展場訪客可透過公網掃 QR Code 下載相片。
"""

import os
import re
import logging
from typing import Optional

logger = logging.getLogger(__name__)

_tunnel = None

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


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


def start_tunnel(port: int = 8000, auth_token: Optional[str] = None, domain: Optional[str] = None) -> str:
    """啟動 ngrok HTTP 隧道，回傳公開 URL。已啟動則直接回傳現有 URL。"""
    global _tunnel

    try:
        from pyngrok import ngrok, conf, exception as ngrok_exc
    except ImportError:
        raise RuntimeError("pyngrok 未安裝，請執行 pip install pyngrok")

    if _tunnel is not None:
        return _tunnel.public_url

    resolved_token = auth_token or os.getenv("NGROK_AUTHTOKEN") or os.getenv("NGROK_AUTH_TOKEN")
    if resolved_token:
        conf.get_default().auth_token = resolved_token

    try:
        if domain:
            last_error = None
            for opts in domain_option_candidates(domain, conf.get_default()):
                try:
                    _tunnel = ngrok.connect(port, "http", **opts)
                    break
                except ngrok_exc.PyngrokNgrokError as e:
                    if "not found in type" not in str(e):
                        raise
                    last_error = e
            else:
                raise last_error
        else:
            _tunnel = ngrok.connect(port, "http")
        logger.info(f"✓ ngrok 隧道已啟動: {_tunnel.public_url}")
        return _tunnel.public_url
    except ngrok_exc.PyngrokNgrokError as e:
        _tunnel = None
        raise RuntimeError(f"ngrok 啟動失敗: {e}") from e


def stop_tunnel() -> None:
    """關閉現有的 ngrok 隧道。"""
    global _tunnel

    try:
        from pyngrok import ngrok
    except ImportError:
        return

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

    logger.info("🛑 ngrok 隧道已關閉")


def get_tunnel_url() -> Optional[str]:
    """回傳目前公開 HTTPS URL，未啟動則回傳 None。"""
    if _tunnel is None:
        return None
    url = _tunnel.public_url
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def is_active() -> bool:
    return _tunnel is not None
