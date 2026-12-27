"""
Cloudflare Tunnel（cloudflared）外網發布管理模組

後台啟動／停止本機的 cloudflared 子程序，讓訪客經 Cloudflare 邊緣連到本機服務：

- 快速通道（quick）：不需 Cloudflare 帳號，``cloudflared tunnel --url http://127.0.0.1:PORT``，
  網址是隨機的 ``https://xxx.trycloudflare.com``，每次啟動都會換。適合測試。
- 具名通道（token）：在 Cloudflare 後台（Zero Trust → Networks → Tunnels）建立通道並設定
  Public Hostname（服務填 ``http://localhost:PORT``），把連線 Token 貼到後台即可，網址固定。
  Token 以環境變數 ``TUNNEL_TOKEN`` 傳給 cloudflared，不會出現在程序列表（ps）裡。

cloudflared 會從本機 loopback 連進服務，並在 ``X-Forwarded-For`` 最後「附加」訪客 IP、
另外送 ``Cf-Connecting-Ip``；後台啟動的通道執行期間 main 會自動信任 loopback 來源（同 ngrok）。
"""

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

from app import config
from app.errors import public_error

logger = logging.getLogger(__name__)

MODES = ("quick", "token")
START_TIMEOUT_SECONDS = 45          # 等待第一條連線註冊成功
HOSTNAME_WAIT_SECONDS = 5           # 具名通道連上後，再等 Cloudflare 下發 ingress 設定（含公開網域）
STOP_TIMEOUT_SECONDS = 8
OUTPUT_LINES_KEPT = 80
OUTPUT_LINES_SHOWN = 25             # 後台「最近輸出」顯示的行數（只給 admin）
# trycloudflare 拒絕建立快速通道（限流 429、5xx、回應沒有通道 ID）時 cloudflared 會立刻結束；
# 這類暫時性錯誤自動重試，兩次之間等待的秒數
QUICK_RETRY_DELAYS_SECONDS = (5, 10)
_QUICK_TRANSIENT_RE = re.compile(
    r"status (429|5\d\d)|rate limit|failed to parse quick tunnel|failed to unmarshal quick tunnel"
    r"|failed to request quick tunnel.*(timeout|deadline|eof|connection reset|refused|temporar)",
    re.IGNORECASE,
)
TOKEN_MIN_LENGTH = 20
TOKEN_MAX_LENGTH = 4096
RELEASE_API_URL = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
DOWNLOAD_TIMEOUT_SECONDS = 120
DOWNLOAD_MAX_BYTES = 200 * 1024 * 1024

_QUICK_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_CONNECTED_RE = re.compile(r"Registered tunnel connection")
_METRICS_RE = re.compile(r"Starting metrics server on (127\.0\.0\.1:\d+)/metrics")
# 「Updated to new configuration config="{\"ingress\":[{\"hostname\":\"photo.example.com\", ...」
_INGRESS_HOSTNAME_RE = re.compile(r'\\?"hostname\\?"\s*:\s*\\?"([A-Za-z0-9.*-]+)\\?"')
_INGRESS_SERVICE_RE = re.compile(r'\\?"service\\?"\s*:\s*\\?"([^"\\]+)\\?"')
_LEVEL_RE = re.compile(r"^\S+\s+(INF|WRN|ERR|DBG|FTL)\s")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")
_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class CloudflaredError(RuntimeError):
    pass


_lock = threading.Lock()
_proc: Optional[subprocess.Popen] = None
_mode: Optional[str] = None
_public_url: Optional[str] = None
_ingress_hostnames: List[str] = []
_ingress_services: List[str] = []
_output: Deque[str] = deque(maxlen=OUTPUT_LINES_KEPT)
_connected = threading.Event()
_was_connected = False              # 這次執行曾經連上過：之後沒有連線就是中斷，不是還在啟動
_metrics_address: Optional[str] = None
_stop_requested = threading.Event()   # 讓等待重試中的 start() 立刻放棄
_last_error: Optional[str] = None
_stopping = False
_launching: Optional[subprocess.Popen] = None   # 啟動中、由 start() 自己回報失敗的子程序


# ── 設定值檢查 ──────────────────────────────────────────────

def normalize_hostname(raw: Optional[str]) -> Optional[str]:
    """正規化公開網域（去除協定與路徑）；空字串回傳 None，格式不合法拋出 ValueError。"""
    value = (raw or "").strip().lower()
    if not value:
        return None
    value = re.sub(r"^https?://", "", value).split("/")[0]
    if not _HOSTNAME_RE.match(value):
        raise ValueError("公開網域格式不正確，例如 photo.example.com")
    return value


def normalize_token(raw: Optional[str]) -> Optional[str]:
    """Cloudflare 後台給的連線 Token（base64）；也接受整段「cloudflared ... --token xxx」或
    「cloudflared service install xxx」指令，只取最後的 Token。"""
    value = (raw or "").strip()
    if not value:
        return None
    if any(ch.isspace() for ch in value):
        value = value.split()[-1]
    if not TOKEN_MIN_LENGTH <= len(value) <= TOKEN_MAX_LENGTH or not _TOKEN_RE.match(value):
        raise ValueError("Tunnel Token 格式不正確，請貼上 Cloudflare 後台顯示的 Token")
    return value


# ── cloudflared 執行檔 ─────────────────────────────────────

def _exe_name() -> str:
    return "cloudflared.exe" if os.name == "nt" else "cloudflared"


def find_binary(bin_dir: Optional[Path] = None) -> Optional[str]:
    """尋找 cloudflared：環境變數 CLOUDFLARED_PATH → PATH → 專案下載目錄。"""
    env_path = os.getenv("CLOUDFLARED_PATH", "").strip()
    if env_path:
        return env_path if Path(env_path).is_file() else None
    found = shutil.which("cloudflared")
    if found:
        return found
    if bin_dir is not None:
        candidate = Path(bin_dir) / _exe_name()
        if candidate.is_file():
            return str(candidate)
    return None


_version_cache: Dict[tuple, Optional[str]] = {}


def binary_version(path: str) -> Optional[str]:
    """cloudflared --version 的版本號；依路徑與修改時間快取（後台每次開啟頁面都會查）。"""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key not in _version_cache:
        _version_cache.clear()
        _version_cache[key] = _read_version(path)
    return _version_cache[key]


def _read_version(path: str) -> Optional[str]:
    try:
        result = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10,
                                **_popen_platform_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"version\s+(\S+)", result.stdout + result.stderr)
    return match.group(1) if match else None


def download_asset_name() -> Optional[str]:
    """這台機器可直接下載的 cloudflared 官方發行檔名；macOS 等不支援時回傳 None（改用套件管理器安裝）。"""
    machine = platform.machine().lower()
    arch = {
        "x86_64": "amd64", "amd64": "amd64",
        "aarch64": "arm64", "arm64": "arm64",
        "armv7l": "arm", "armv6l": "arm",
        "i386": "386", "i686": "386", "x86": "386",
    }.get(machine)
    if arch is None:
        return None
    if sys.platform.startswith("linux"):
        return f"cloudflared-linux-{arch}"
    if os.name == "nt" and arch in ("amd64", "386"):
        return f"cloudflared-windows-{arch}.exe"
    return None


def _http_get(url: str, accept: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "photobooth-core"})


def install_binary(bin_dir: Path, commit: Callable[[Callable[[], None]], None] = lambda write: write()) -> str:
    """從 cloudflared 官方 GitHub Releases 下載最新版到 bin_dir，並以 GitHub 提供的 SHA-256 驗證。

    commit 在換上新檔案的當下確認授權，拋出例外就保留原本的檔案。
    """
    asset_name = download_asset_name()
    if asset_name is None:
        raise CloudflaredError(
            "這個作業系統無法自動下載，請自行安裝 cloudflared（例如 macOS：brew install cloudflared）"
        )
    try:
        with urllib.request.urlopen(_http_get(RELEASE_API_URL, "application/vnd.github+json"),
                                    timeout=30) as response:
            release = json.load(response)
    except (OSError, ValueError) as exc:
        raise CloudflaredError(f"無法取得 cloudflared 最新版本資訊：{exc}") from exc
    asset = next((a for a in release.get("assets", []) if a.get("name") == asset_name), None)
    if not asset or not str(asset.get("browser_download_url", "")).startswith("https://github.com/cloudflare/cloudflared/"):
        raise CloudflaredError(f"最新版本中找不到 {asset_name}")
    digest = str(asset.get("digest") or "")
    if not digest.startswith("sha256:"):
        raise CloudflaredError("GitHub 沒有提供這個版本的 SHA-256，無法驗證下載內容，已取消；請稍後再試或自行安裝 cloudflared")
    expected = digest.split(":", 1)[1].lower()

    bin_dir = Path(bin_dir)
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CloudflaredError(f"無法建立 cloudflared 安裝資料夾：{public_error(exc)}；請改用套件管理器安裝 cloudflared") from exc
    target = bin_dir / _exe_name()
    partial = target.with_name(target.name + ".download")
    sha = hashlib.sha256()
    size = 0
    try:
        with urllib.request.urlopen(_http_get(asset["browser_download_url"], "application/octet-stream"),
                                    timeout=DOWNLOAD_TIMEOUT_SECONDS) as response, open(partial, "wb") as out:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > DOWNLOAD_MAX_BYTES:
                    raise CloudflaredError("下載檔案過大，已中止")
                sha.update(chunk)
                out.write(chunk)
        if sha.hexdigest() != expected:
            raise CloudflaredError("下載的 cloudflared 雜湊值與官方發行不符，已刪除")
        os.chmod(partial, 0o755)
        commit(lambda: os.replace(partial, target))
    except OSError as exc:
        raise CloudflaredError(f"cloudflared 下載失敗：{public_error(exc)}") from exc
    finally:
        if partial.exists():
            try:
                partial.unlink()
            except OSError:
                pass
    logger.info(f"✓ 已下載 cloudflared {release.get('tag_name', '')} 至 {target}"
                + "（SHA-256 已驗證）")
    return str(target)


# ── 子程序 ────────────────────────────────────────────────

def _popen_platform_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _handle_line(line: str) -> None:
    global _public_url, _was_connected, _metrics_address
    _output.append(line)
    if _mode == "quick" and _public_url is None:
        match = _QUICK_URL_RE.search(line)
        if match and "api.trycloudflare.com" not in match.group(0):
            _public_url = match.group(0)
    if "configuration" in line and "ingress" in line:
        _ingress_hostnames[:] = [h for h in _INGRESS_HOSTNAME_RE.findall(line) if "*" not in h]
        _ingress_services[:] = _INGRESS_SERVICE_RE.findall(line)
    if match := _METRICS_RE.search(line):
        _metrics_address = match.group(1)
    if _CONNECTED_RE.search(line):
        _was_connected = True
        _connected.set()
    level = _LEVEL_RE.match(line)
    # 沒有時間與等級的裸行是 cloudflared 結束前印出的錯誤（例如「failed to request quick Tunnel」），
    # 要跟 ERR 一樣寫進系統日誌，無桌面的伺服器才查得到原因
    if level is None or level.group(1) in ("ERR", "FTL"):
        logger.warning(f"cloudflared: {line}")
    else:
        logger.debug(f"cloudflared: {line}")


def _reader(proc: subprocess.Popen) -> None:
    global _last_error
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip()
        if line:
            _handle_line(line)
    code = proc.wait()
    if not _stopping and proc is _proc and proc is not _launching:
        _last_error = _failure_detail() or f"cloudflared 已結束（代碼 {code}）"
        logger.warning(f"⚠ cloudflared 意外結束（代碼 {code}）：{_last_error}")


def _failure_detail() -> Optional[str]:
    """從輸出中挑出最有用的錯誤訊息。"""
    for line in reversed(_output):
        if _LEVEL_RE.match(line) is None and not line.startswith(("+", "|")):
            return line[:300]  # 結束前印出的裸行錯誤
    for line in reversed(_output):
        if " ERR " in line or " FTL " in line or "not valid" in line or "failed" in line.lower():
            return re.sub(r"^\S+\s+(ERR|FTL|INF|WRN)\s+", "", line)[:300]
    # 只剩一般訊息時不當成原因（例如程序被強制結束，最後一行是「已連線」）
    return _output[-1][:300] if _output and " INF " not in _output[-1] else None


def _launch_and_wait(binary: str, port: int, mode: str, token: Optional[str]) -> None:
    """啟動一次 cloudflared 並等到第一條連線註冊成功；失敗時子程序已結束並拋出 CloudflaredError。"""
    global _proc, _mode, _public_url, _stopping, _launching, _was_connected, _metrics_address
    env = dict(os.environ)
    env.pop("TUNNEL_TOKEN", None)
    # 指定 metrics 位址：之後從它的 /ready 得知是否還連著 Cloudflare（只聽本機）
    args = [binary, "tunnel", "--no-autoupdate", "--metrics", "127.0.0.1:0"]
    if mode == "quick":
        args += ["--url", f"http://127.0.0.1:{int(port)}"]
    else:
        args += ["run"]
        env["TUNNEL_TOKEN"] = token or ""

    with _lock:
        _connected.clear()
        _was_connected, _metrics_address = False, None
        _ingress_hostnames.clear()
        _ingress_services.clear()
        _mode, _public_url, _stopping = mode, None, False
        try:
            proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
                **_popen_platform_kwargs(),
            )
        except OSError as exc:
            raise CloudflaredError(f"無法執行 cloudflared：{public_error(exc)}") from exc
        _proc = _launching = proc
        reader = threading.Thread(target=_reader, args=(proc,), name="cloudflared-output", daemon=True)
        reader.start()

    try:
        _wait_until_connected(proc, reader)
    finally:
        _launching = None


def _wait_until_connected(proc: subprocess.Popen, reader: threading.Thread) -> None:
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _connected.wait(0.2):
            return
        if proc.poll() is not None:
            reader.join(timeout=2)  # 讓讀取執行緒收完最後的輸出
            detail = _failure_detail() or f"代碼 {proc.returncode}"
            _clear_process(proc)
            raise CloudflaredError(f"cloudflared 啟動失敗：{detail}")
    detail = _failure_detail()
    _terminate(proc)
    raise CloudflaredError("cloudflared 在時限內沒有連上 Cloudflare" + (f"：{detail}" if detail else ""))


def start(port: int, mode: str = "quick", token: Optional[str] = None,
          hostname: Optional[str] = None, bin_dir: Optional[Path] = None) -> Dict[str, Any]:
    """啟動 cloudflared；等到第一條連線註冊成功才回傳。已啟動則直接回傳目前狀態。"""
    global _proc, _mode, _public_url, _last_error, _stopping
    if mode not in MODES:
        raise CloudflaredError("不支援的通道模式")
    with _lock:
        if _proc is not None and _proc.poll() is None:
            return status()
        binary = find_binary(bin_dir)
        if binary is None:
            raise CloudflaredError("找不到 cloudflared，請先在後台按「下載 cloudflared」或自行安裝")
        if mode == "token" and not token:
            raise CloudflaredError("具名通道需要 Tunnel Token")
        _output.clear()
        _last_error = None
        _stop_requested.clear()

    attempts = 1 + (len(QUICK_RETRY_DELAYS_SECONDS) if mode == "quick" else 0)
    for attempt in range(attempts):
        if attempt:
            delay = QUICK_RETRY_DELAYS_SECONDS[attempt - 1]
            logger.warning(f"⚠ Cloudflare 暫時拒絕建立快速通道，{delay} 秒後重試（第 {attempt + 1} 次）")
            if _stop_requested.wait(delay):
                raise CloudflaredError("啟動已取消")
        try:
            _launch_and_wait(binary, port, mode, token)
            break
        except CloudflaredError as exc:
            transient = exc.args and exc.args[0].startswith("cloudflared 啟動失敗") and \
                _QUICK_TRANSIENT_RE.search(str(exc))
            if attempt + 1 < attempts and transient:
                continue
            _last_error = str(exc)
            logger.warning(f"⚠ {exc}")
            raise

    if mode == "token":
        if hostname:
            _public_url = f"https://{hostname}"
        else:
            wait_until = time.monotonic() + HOSTNAME_WAIT_SECONDS
            while not _ingress_hostnames and time.monotonic() < wait_until:
                time.sleep(0.1)
            if _ingress_hostnames:
                _public_url = f"https://{_ingress_hostnames[0]}"
    elif _public_url is None:
        stop()
        _last_error = "cloudflared 已連線，但輸出中找不到 trycloudflare.com 網址"
        logger.warning(f"⚠ {_last_error}")
        raise CloudflaredError(_last_error)
    logger.info(f"✓ Cloudflare Tunnel 已啟動（{'快速通道' if mode == 'quick' else '具名通道'}）：{_public_url or '未取得公開網址'}")
    return status()


def _clear_process(proc: subprocess.Popen) -> None:
    global _proc
    with _lock:
        if _proc is proc:
            _proc = None


def stop() -> bool:
    """停止 cloudflared；回傳是否確認程序已經結束（沒有管理中的程序時無從確認）。"""
    global _proc, _public_url, _stopping, _last_error
    _stop_requested.set()
    with _lock:
        proc, _proc = _proc, None
        _stopping = True
        _public_url = None
        _last_error = None
        _connected.clear()
    if proc is None:
        return False
    try:
        _terminate(proc)
    except subprocess.TimeoutExpired:
        logger.error("✗ cloudflared 沒有在時限內結束")
        return False
    logger.info("🛑 Cloudflare Tunnel 已關閉")
    return True


def _terminate(proc: subprocess.Popen) -> None:
    global _proc, _stopping
    with _lock:
        _stopping = True
        if _proc is proc:
            _proc = None
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=STOP_TIMEOUT_SECONDS)


def is_running() -> bool:
    """子程序是否仍在執行（尚未連上也算）；用來決定是否信任 loopback 轉送的 X-Forwarded-For。"""
    proc = _proc
    return proc is not None and proc.poll() is None


def process_id() -> Optional[int]:
    proc = _proc
    return proc.pid if proc is not None else None


def refresh_connection() -> None:
    """向 cloudflared 的 /ready 詢問目前有幾條連線；斷線時程序還在（它會自己重連），只看程序會一直顯示已連線。"""
    address = _metrics_address
    if address is None or not is_running():
        return
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{address}/ready", timeout=config.CLOUDFLARE_READY_TIMEOUT_SECONDS):
            ready = True
    except urllib.error.HTTPError as exc:
        if exc.code != 503:
            return
        ready = False
    except OSError:
        return  # 問不到就維持原本的判斷
    if ready and not _connected.is_set():
        logger.info("✓ cloudflared 已重新連上 Cloudflare")
        _connected.set()
    elif not ready and _was_connected and _connected.is_set():
        logger.warning("⚠ cloudflared 與 Cloudflare 的連線中斷，正在自動重新連線")
        _connected.clear()


def is_active() -> bool:
    """通道已連上 Cloudflare 且子程序仍在執行。"""
    return is_running() and _connected.is_set()


def get_tunnel_url() -> Optional[str]:
    """連線暫時中斷時仍回傳：cloudflared 會以同一個網址重新連上。"""
    return _public_url if is_running() and (_connected.is_set() or _was_connected) else None


def ingress_port_mismatch(port: int) -> Optional[str]:
    """具名通道在 Cloudflare 後台設定的服務不是指向本機這個 port 時，回傳該服務網址。"""
    services = [s for s in _ingress_services if s.startswith(("http://", "https://"))]
    if _mode != "token" or not services:
        return None
    local = {f"http://localhost:{port}", f"http://127.0.0.1:{port}", f"http://[::1]:{port}"}
    for service in services:
        if service.rstrip("/") in local:
            return None
    return services[0]


def status() -> Dict[str, Any]:
    running = is_running()
    return {
        "active": running and _connected.is_set(),
        "starting": running and not _connected.is_set() and not _was_connected,
        "reconnecting": running and not _connected.is_set() and _was_connected,
        "mode": _mode if running else None,
        "public_url": get_tunnel_url(),
        "ingress_hostnames": list(_ingress_hostnames) if running else [],
        "last_error": None if running else _last_error,
    }


def recent_output() -> List[str]:
    """最近的 cloudflared 輸出（Token 以環境變數傳入，不會出現在輸出中）。"""
    return list(_output)[-OUTPUT_LINES_SHOWN:]
