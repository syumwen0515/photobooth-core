"""判斷請求來源：客人真實 IP、可信代理、管理員 IP 白名單、Origin 與 CSRF。"""

import functools
import hashlib
import hmac
import ipaddress
import logging
import secrets
from typing import Any, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from fastapi import Request, WebSocket

from app import app_state, auth, config, connection_settings

logger = logging.getLogger(__name__)

csrf_key = secrets.token_bytes(config.CSRF_TOKEN_BYTES)


@functools.lru_cache(maxsize=8)
def _trusted_proxy_networks(entries: Tuple[str, ...]) -> Tuple[Any, ...]:
    networks = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue  # 非 IP 的項目（例如測試用的主機名稱）只做字串比對
    return tuple(networks)


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_trusted_proxy(host: str) -> bool:
    # 後台啟動的 ngrok／cloudflared 從本機 loopback 轉送，並且一定會在 X-Forwarded-For 最後「附加」
    # 客人真實 IP（ngrok 官方文件；Cloudflare 文件與 cloudflared 實測相同），所以通道執行期間
    # 自動信任 loopback，不必另外設定 TRUSTED_PROXY_IPS。
    if connection_settings.tunnel_running() and _is_loopback(host):
        return True
    if not config.TRUSTED_PROXY_IPS:
        return False
    if host in config.TRUSTED_PROXY_IPS:
        return True
    return _ip_in_networks(host, _trusted_proxy_networks(tuple(sorted(config.TRUSTED_PROXY_IPS))))


def get_client_ip(request: Request | WebSocket) -> str:
    """客人的 IP：只有 TCP 連線來自可信代理（TRUSTED_PROXY_IPS，可用 IP 或 CIDR）時才看 X-Forwarded-For。

    從 X-Forwarded-For 的右邊往左找第一個不是可信代理的位址。最左邊的值是客人自己能填的，
    代理若是「附加」而非覆寫，取最左邊就能被偽造；從右邊取在覆寫與附加兩種代理下都正確。
    未設定 TRUSTED_PROXY_IPS 時（預設）直接使用 TCP 遠端位址。
    """
    client_host = request.client.host if request.client else ""
    if _is_trusted_proxy(client_host):
        hops = [
            hop.strip()
            for header in request.headers.getlist("x-forwarded-for")
            for hop in header.split(",")
            if hop.strip()
        ]
        for hop in reversed(hops):
            if not _is_trusted_proxy(hop):
                return hop
        if hops:
            return hops[0]
        # Cloudflare 一定會送 Cf-Connecting-Ip；X-Forwarded-For 被移除時（例如 Cloudflare 的
        # 「Remove visitor IP headers」轉換規則或中間代理只保留 CF 標頭）才改用它。
        # 有 X-Forwarded-For 時不看它：同一台機器上的 ngrok 會原樣轉送訪客自己填的 Cf-Connecting-Ip。
        cf_ip = request.headers.get(config.CLOUDFLARE_CLIENT_IP_HEADER, "").strip()
        try:
            return str(ipaddress.ip_address(cf_ip))
        except ValueError:
            pass
    return client_host or "unknown"


@functools.lru_cache(maxsize=8)
def _parse_networks(values: Tuple[str, ...]) -> Tuple[Any, ...]:
    return tuple(ipaddress.ip_network(value, strict=False) for value in values)


def is_direct_local_request(request: Request | WebSocket) -> bool:
    """在伺服器本機直接開啟（TCP 來源為 loopback 且未經任何代理或通道）。

    ngrok 與反向代理同樣從本機連進來，但通常會加上轉送標頭；沒加時（例如代理設定漏了），
    網址主機仍是對外網域，所以主機名稱也必須是 localhost 或 loopback 位址。
    """
    client_host = request.client.host if request.client else ""
    if not _is_loopback(client_host) or request.url.hostname not in config.LOOPBACK_HOSTNAMES:
        return False
    return not any(header in request.headers for header in config.DIRECT_LOCAL_PROXY_HEADERS)


def forwarded_ip_ignored(request: Request | WebSocket) -> bool:
    """請求經本機的代理或通道（例如另外執行的 ngrok）轉送，但 loopback 不在可信代理內，
    所以客人的真實 IP 被忽略、所有人都會被當成 127.0.0.1。"""
    client_host = request.client.host if request.client else ""
    return (
        _is_loopback(client_host)
        and ("x-forwarded-for" in request.headers or config.CLOUDFLARE_CLIENT_IP_HEADER in request.headers)
        and not _is_trusted_proxy(client_host)
    )


_forwarded_ip_warning_logged = False


def warn_if_forwarded_ip_ignored(request: Request | WebSocket) -> None:
    global _forwarded_ip_warning_logged
    if _forwarded_ip_warning_logged or not forwarded_ip_ignored(request):
        return
    _forwarded_ip_warning_logged = True
    logger.warning(
        "收到經本機代理、ngrok 或 cloudflared 轉送的請求，但 TRUSTED_PROXY_IPS 未包含 loopback，"
        "所有訪客都會被當成 127.0.0.1（共用速率限制與掃描封鎖）。"
        "若另外執行的 ngrok、cloudflared 或反向代理跑在同一台機器，請設定 TRUSTED_PROXY_IPS=127.0.0.1,::1"
    )


def _ip_in_networks(ip: str, networks: Tuple[Any, ...]) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(address in network for network in networks)


def admin_ip_allowed(request: Request | WebSocket) -> bool:
    # 不知道原本有沒有白名單時不當成沒有限制，只留下在伺服器本機開啟的救援通道
    if app_state.runtime_settings.is_unknown("admin_allowed_networks"):
        return is_direct_local_request(request)
    networks = _parse_networks(tuple(app_state.setting("admin_allowed_networks")))
    if not networks:
        return True
    # 救援通道：白名單設錯時，仍可在伺服器本機直接開啟後台修正
    if is_direct_local_request(request):
        return True
    return _ip_in_networks(get_client_ip(request), networks)


def origin_allowed(request: Request | WebSocket, trusted_origins: Optional[List[str]] = None) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if trusted_origins is None:
        trusted_origins = app_state.setting("csrf_trusted_origins")
    allowed = set(trusted_origins)
    for base_url in (config.PUBLIC_BASE_URL, connection_settings.active_tunnel_url()):
        parsed = urlsplit(base_url or "")
        if parsed.scheme in ("http", "https") and parsed.netloc:
            allowed.add(f"{parsed.scheme}://{parsed.netloc}")
    if not config.PRODUCTION_MODE or (
        # 救援通道：在伺服器本機或經 ssh -L 通道以 localhost 開啟後台時，信任這個本機網址
        # （該函式只接受 loopback 主機名稱，避免 DNS rebinding 借用任意 Host）
        is_direct_local_request(request)
    ):
        scheme = "https" if request.url.scheme in ("https", "wss") else "http"
        allowed.add(f"{scheme}://{request.url.netloc}")
    return origin in allowed


def csrf_token(request: Request) -> Optional[str]:
    session = request.cookies.get(config.SESSION_COOKIE_NAME)
    if session and auth.validate_session(session, touch=False):
        credential = f"session:{session}"
    else:
        cookie = request.cookies.get(config.CSRF_COOKIE_NAME)
        if not cookie:
            return None
        credential = f"anonymous:{cookie}"
    return hmac.new(csrf_key, credential.encode("utf-8"), hashlib.sha256).hexdigest()


def is_admin_path(path: str) -> bool:
    return (
        path in config.ADMIN_PAGE_ROUTES
        or path == config.API_AUTH_PREFIX
        or path.startswith(config.API_AUTH_PREFIX + "/")
        or path == config.API_ADMIN_PREFIX
        or path.startswith(config.API_ADMIN_PREFIX + "/")
        or path == config.STATIC_INCOMING_ROUTE
        or path.startswith(config.STATIC_INCOMING_ROUTE + "/")
    )


def access_lockout_problem(request: Request, values: Mapping[str, Any]) -> Optional[str]:
    """套用這組設定後，目前這個連線會不會被擋在後台外；會的話回傳原因。"""
    networks = _parse_networks(tuple(values["admin_allowed_networks"]))
    client_ip = get_client_ip(request)
    if networks and not is_direct_local_request(request) and not _ip_in_networks(client_ip, networks):
        return f"你目前的連線 IP 是 {client_ip}，不在新的白名單內；儲存後會無法進入後台，請先把它加入白名單"
    if not origin_allowed(request, list(values["csrf_trusted_origins"])):
        return f"目前使用的網址 {request.headers.get('origin')} 不在信任來源內；儲存後後台將無法操作，請先把它加入"
    return None
