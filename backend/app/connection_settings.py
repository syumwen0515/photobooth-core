"""對外連線的設定讀寫：ngrok、Cloudflare Tunnel、LINE BOT 與公開網址。"""

import json
import logging
import os
from typing import Any, Dict, Optional, Tuple

from fastapi import Request

from app import app_state, cloudflared_manager, config, line_bot, ngrok_manager, pickup_codes
from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)


def tunnel_running() -> bool:
    """後台啟動的 ngrok 或 Cloudflare Tunnel 正在執行（兩者都從本機 loopback 轉送）。"""
    return ngrok_manager.is_active() or cloudflared_manager.is_running()


def active_tunnel_url() -> Optional[str]:
    """目前執行中通道的公開網址（ngrok 與 Cloudflare Tunnel 不會同時執行）。"""
    if ngrok_manager.is_active():
        return ngrok_manager.get_tunnel_url()
    return cloudflared_manager.get_tunnel_url()


# ── ngrok Token 儲存（優先序低於環境變數 NGROK_AUTHTOKEN）────
def ngrok_env_token() -> Optional[str]:
    return os.getenv("NGROK_AUTHTOKEN") or os.getenv("NGROK_AUTH_TOKEN") or None


def load_ngrok_token() -> Optional[str]:
    return ngrok_env_token() or _read_ngrok_config().get("auth_token") or None


def _read_ngrok_config() -> Dict[str, Any]:
    if config.NGROK_CONFIG_FILE.exists():
        try:
            cfg = json.loads(config.NGROK_CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                return cfg
        except Exception:
            pass
    return {}


def _write_ngrok_config(cfg: Dict[str, Any]) -> None:
    atomic_write_json(config.NGROK_CONFIG_FILE, cfg, indent=None)
    app_state.log_redactor.invalidate_secrets()


def ngrok_has_stored() -> bool:
    """後台是否存有可以清除的 Token 或網域（不含環境變數）。"""
    cfg = _read_ngrok_config()
    return bool(cfg.get("auth_token") or cfg.get("domain"))


def clear_ngrok_config() -> None:
    config.NGROK_CONFIG_FILE.unlink(missing_ok=True)
    ngrok_manager.forget_token()
    app_state.log_redactor.invalidate_secrets()


def save_ngrok_token(auth_token: str) -> None:
    cfg = _read_ngrok_config()
    cfg["auth_token"] = auth_token
    _write_ngrok_config(cfg)


# ── ngrok 自訂網域（優先序低於環境變數 NGROK_DOMAIN）────
def ngrok_env_domain() -> Optional[str]:
    try:
        return ngrok_manager.normalize_domain(os.getenv("NGROK_DOMAIN"))
    except ValueError:
        logger.warning("⚠️ NGROK_DOMAIN 格式不正確，已忽略")
        return None


def load_ngrok_domain() -> Optional[str]:
    if env_domain := ngrok_env_domain():
        return env_domain
    try:
        return ngrok_manager.normalize_domain(_read_ngrok_config().get("domain"))
    except ValueError:
        return None


def save_ngrok_domain(domain: Optional[str]) -> None:
    cfg = _read_ngrok_config()
    if domain:
        cfg["domain"] = domain
    else:
        cfg.pop("domain", None)
    _write_ngrok_config(cfg)


# ── Cloudflare Tunnel 設定（Token 優先序低於環境變數 CLOUDFLARE_TUNNEL_TOKEN）────
def read_cloudflare_config() -> Dict[str, Any]:
    try:
        cfg = json.loads(config.CLOUDFLARE_CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def write_cloudflare_config(cfg: Dict[str, Any]) -> None:
    atomic_write_json(config.CLOUDFLARE_CONFIG_FILE, cfg, indent=None)
    app_state.log_redactor.invalidate_secrets()


def cloudflare_has_stored() -> bool:
    """後台是否存有可以清除的 Token 或網域（不含環境變數）。"""
    cfg = read_cloudflare_config()
    return bool(cfg.get("token") or cfg.get("hostname"))


def clear_cloudflare_config() -> None:
    config.CLOUDFLARE_CONFIG_FILE.unlink(missing_ok=True)
    app_state.log_redactor.invalidate_secrets()


def cloudflare_env_token() -> Optional[str]:
    try:
        return cloudflared_manager.normalize_token(os.getenv("CLOUDFLARE_TUNNEL_TOKEN"))
    except ValueError:
        logger.warning("⚠️ CLOUDFLARE_TUNNEL_TOKEN 格式不正確，已忽略")
        return None


def cloudflare_env_hostname() -> Optional[str]:
    try:
        return cloudflared_manager.normalize_hostname(os.getenv("CLOUDFLARE_TUNNEL_HOSTNAME"))
    except ValueError:
        logger.warning("⚠️ CLOUDFLARE_TUNNEL_HOSTNAME 格式不正確，已忽略")
        return None


def cloudflare_settings() -> Tuple[str, Optional[str], Optional[str]]:
    """(模式, Token, 公開網域)；環境變數優先。有 Token 環境變數時預設為具名通道。"""
    cfg = read_cloudflare_config()
    env_token = cloudflare_env_token()
    token = env_token
    if token is None:
        try:
            token = cloudflared_manager.normalize_token(cfg.get("token"))
        except ValueError:
            token = None
    hostname = cloudflare_env_hostname()
    if hostname is None:
        try:
            hostname = cloudflared_manager.normalize_hostname(cfg.get("hostname"))
        except ValueError:
            hostname = None
    mode = cfg.get("mode")
    if mode not in config.CLOUDFLARE_TUNNEL_MODES:
        mode = "token" if env_token else "quick"
    return mode, token, hostname


# ── LINE BOT 設定儲存 ────────────────────────────────────────
def line_env_config() -> Optional[Dict[str, str]]:
    env_secret = os.getenv("LINE_CHANNEL_SECRET", "").strip()
    env_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    if env_secret and env_token:
        return {"channel_secret": env_secret, "channel_access_token": env_token}
    return None


def load_line_config() -> Optional[Dict[str, str]]:
    # 環境變數優先序高於 JSON 檔案（適合生產部署，避免 token 明文落盤）
    if env_config := line_env_config():
        return env_config
    if config.LINE_CONFIG_FILE.exists():
        try:
            cfg = json.loads(config.LINE_CONFIG_FILE.read_text(encoding="utf-8"))
            if cfg.get("channel_secret") and cfg.get("channel_access_token"):
                return cfg
        except Exception:
            pass
    return None


def save_line_config(channel_secret: str, channel_access_token: str) -> None:
    atomic_write_json(
        config.LINE_CONFIG_FILE,
        {"channel_secret": channel_secret, "channel_access_token": channel_access_token},
        indent=None,
    )
    app_state.log_redactor.invalidate_secrets()


def clear_line_config() -> None:
    config.LINE_CONFIG_FILE.unlink(missing_ok=True)
    app_state.log_redactor.invalidate_secrets()


def verify_line_bot() -> Dict[str, Any]:
    """向 LINE 確認目前使用的 Access Token，並記住結果（同步，會連網）。"""
    cfg = load_line_config()
    if cfg is None or not line_bot.is_configured():
        return line_bot.verification()
    return line_bot.set_verification(line_bot.check_access_token(cfg["channel_access_token"]))


def get_public_base_url() -> str:
    url = active_tunnel_url()
    if url:
        return url.rstrip("/")
    url = config.PUBLIC_BASE_URL.rstrip("/") if config.PUBLIC_BASE_URL else ""
    if url.startswith("http://"):
        url = "https://" + url[7:]
    return url


def init_line_bot(cfg: Dict[str, str]) -> None:
    try:
        line_bot.init(
            channel_secret=cfg["channel_secret"],
            channel_access_token=cfg["channel_access_token"],
            code_lookup=pickup_codes.lookup_code,
            get_base_url=get_public_base_url,
        )
    except Exception as e:
        logger.warning(f"⚠️ LINE BOT 初始化失敗: {e}")


def reload_line_bot() -> bool:
    """依目前設定（環境變數優先）重新啟用 LINE BOT；沒有憑證時停用並回傳 False。"""
    line_bot.reset()
    cfg = load_line_config()
    if cfg is None:
        return False
    init_line_bot(cfg)
    return True


def server_port(http_request: Request) -> int:
    # 優先使用 uvicorn 實際監聽的 port，避免與 PORT 設定不一致
    server = http_request.scope.get("server")
    return server[1] if server and server[1] else config.NGROK_DEFAULT_PORT
