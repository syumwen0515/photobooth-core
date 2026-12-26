"""
拍貼機配置模塊
包含所有系統級配置、常數和環境變數
"""

import os
import re
import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from app.origins import normalize_origin

# 應用程式設定
APP_TITLE = "智能拍貼機邊緣端系統"
APP_VERSION = "0.6.0"
APP_DESCRIPTION = "支援 WebSocket 即時預覽、取件碼系統、LINE BOT 整合的展場級拍貼系統"

# 目錄路徑配置
BASE_DIR = Path(__file__).resolve().parent.parent
# PB_TEST_STORAGE_DIR 只給自動測試使用（tests/conftest.py），避免測試在正式資料夾建立帳號或照片；
# 正式環境要換位置請照 deploy/README.md 2.3 用符號連結
STORAGE_DIR = Path(os.getenv("PB_TEST_STORAGE_DIR") or BASE_DIR / "storage")
INCOMING_DIR = STORAGE_DIR / "incoming"
TEMPLATE_DIR = BASE_DIR / "app" / "templates"

for directory in [INCOMING_DIR, TEMPLATE_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

# 檔案類型設定
SUPPORTED_IMAGE_FORMATS = ('.jpg', '.jpeg', '.png', '.webp')
# 相機資料夾裡看得出是照片或影片、但系統不能使用的檔案：後台總覽會列出檔名與原因（副檔名 → 原因代碼）
UNSUPPORTED_MEDIA_FORMATS = {
    **dict.fromkeys(('.heic', '.heif', '.hif', '.avif'), "heic"),
    **dict.fromkeys(('.cr2', '.cr3', '.nef', '.arw', '.raf', '.orf', '.rw2', '.dng', '.pef', '.srw'), "raw"),
    **dict.fromkeys(('.mp4', '.mov', '.avi', '.mts', '.m4v'), "video"),
    **dict.fromkeys(('.tif', '.tiff', '.bmp', '.gif', '.jxl'), "other"),
}
RESET_FAILURE_LIST_LIMIT = 10  # 重置結果最多列出幾個刪不掉的檔名
UNSUPPORTED_LIST_LIMIT = 5  # 後台一次最多列出幾個檔名（另附總數）
# 取件下載前移除的中繼資料（app/photo_metadata.py）：PNG 丟棄的區塊、串流讀檔大小、解析失敗時重新編碼的 JPEG 品質
PHOTO_STRIP_PNG_CHUNKS = frozenset({b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"})
# WebP 只保留顯示影像需要的區塊，其餘（EXIF、XMP 與不認識的區塊）一律丟棄
PHOTO_KEEP_WEBP_CHUNKS = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ICCP", b"ALPH", b"ANIM", b"ANMF"})
PHOTO_STRIP_STREAM_CHUNK_BYTES = 256 * 1024
PHOTO_STRIP_REENCODE_JPEG_QUALITY = 95
WEBP_FORMAT = "WEBP"
WEBP_MEDIA_TYPE = "image/webp"
WEBP_EXTENSION = ".webp"
WEBP_METHOD = 6
JPEG_FORMAT = "JPEG"
JPEG_MEDIA_TYPE = "image/jpeg"
JPEG_EXTENSION = ".jpg"
PNG_MEDIA_TYPE = "image/png"
THUMB_JPEG_QUALITY = 82

# WebSocket 設定
WS_PHOTO_ROUTE = "/ws/photos"
WS_MESSAGE_TYPE_NEW_INCOMING = "new_incoming"
WS_MESSAGE_TYPE_UNSUPPORTED_INCOMING = "unsupported_incoming"
WS_MESSAGE_TYPE_PHOTOS_DELETED = "photos_deleted"

# 檔案上傳設定
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB

# 監聽服務設定
WATCHER_STABILITY_INTERVAL = 0.5  # 檢查照片檔案大小的間隔（秒）
WATCHER_STABILITY_CHECKS = 3  # 大小連續不變的檢查次數
WATCHER_STABILITY_TIMEOUT = 120.0  # 等待檔案寫入完成的最長時間（秒）
# 相機照片寫入完成後改成不重複的檔名；Windows 上同步軟體可能還占用檔案，等一下再試
INCOMING_RENAME_ATTEMPTS = 10
INCOMING_RENAME_RETRY_SECONDS = 1.0
# 系統自己產生的照片檔名：毫秒時間戳 + 底線（後台上傳、客戶自拍與改名後的相機照片）
INCOMING_NAME_PATTERN = r"\d{13}_"
INCOMING_STEM_MAX_LENGTH = 32
# 同一個檔名在這段時間內只通知後台一次（路由與 Watchdog 都會看到同一張照片），須長於上面的等待時間
PHOTO_ANNOUNCE_DEDUP_SECONDS = WATCHER_STABILITY_TIMEOUT + 30.0

# CORS 配置
# 若未設定環境變數則不允許任何跨來源，請透過 CORS_ORIGINS 指定允許的來源
_cors_env = os.getenv("CORS_ORIGINS", "")
try:
    CORS_ORIGINS = [normalize_origin(o.strip()) for o in _cors_env.split(",") if o.strip()]
except ValueError as exc:
    # 允許帶 cookie 的跨來源請求，所以不接受 *：否則任何網站都能讀取已登入管理員的資料
    raise ValueError(f"CORS_ORIGINS 設定無效：{exc}") from exc
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "DELETE", "OPTIONS"]
CORS_ALLOW_HEADERS = ["Content-Type", "Cookie", "X-Requested-With", "X-CSRF-Token"]

# 日誌設定
LOG_LEVEL_CHOICES = ("DEBUG", "INFO", "WARNING", "ERROR")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
if LOG_LEVEL not in LOG_LEVEL_CHOICES:
    raise ValueError(f"LOG_LEVEL must be one of {', '.join(LOG_LEVEL_CHOICES)}")
LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"

# 後台「維護 → 系統日誌」：除了輸出到終端機／journald，另寫一份輪替日誌檔供後台檢視與下載。
# 日誌檔放在 storage 外，不會進入備份，也不會被系統重置清除；寫入前先遮蔽 Token、密碼等敏感值。
LOG_FILE_ENABLED = os.getenv("LOG_FILE_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
LOG_DIR = Path(os.getenv("LOG_DIR", str(BASE_DIR / "logs"))).resolve()
LOG_FILE_NAME = "photobooth.log"
LOG_FILE_MAX_BYTES = int(os.getenv("LOG_FILE_MAX_BYTES", str(2 * 1024 * 1024)))
LOG_FILE_BACKUP_COUNT = int(os.getenv("LOG_FILE_BACKUP_COUNT", "5"))
if LOG_FILE_MAX_BYTES < 64 * 1024:
    raise ValueError("LOG_FILE_MAX_BYTES must be at least 65536")
if not 1 <= LOG_FILE_BACKUP_COUNT <= 20:
    raise ValueError("LOG_FILE_BACKUP_COUNT must be between 1 and 20")
# 未設 PB_INITIAL_ADMIN_PASSWORD 時，隨機產生的初次密碼只寫進這個檔案（權限 0600），不寫進日誌。
# 預設放在 LOG_DIR：正式部署時服務帳號一定能寫入（backend/ 本身通常屬於 root），且不在 storage 內、不進備份；
# 後台「系統日誌」只讀 photobooth.log*，看不到這個檔案。admin 改密碼後自動刪除。
INITIAL_ADMIN_PASSWORD_FILE = Path(
    os.getenv("PB_INITIAL_ADMIN_PASSWORD_FILE", str(LOG_DIR / "initial-admin-password.txt"))
).resolve()
# 同時寫入日誌檔的第三方 logger（uvicorn 的 logger 不往 root 傳遞，需個別掛上）
LOG_FILE_EXTRA_LOGGERS = ("uvicorn", "uvicorn.access")
LOG_VIEW_DEFAULT_LIMIT = 200
LOG_VIEW_MAX_LIMIT = 500
LOG_VIEW_QUERY_MAX_LENGTH = 100
# 取件碼等同照片的存取憑證，日誌中這些路徑後面的取件碼一律遮蔽
LOG_REDACT_CODE_PATH_PREFIXES = ("/download/", "/api/photo/")  # 網頁取件的 POST /api/pickup 取件碼在 body，不進日誌

# API 設定
API_ADMIN_PREFIX = "/api/admin"
API_AUTH_PREFIX = "/api/auth"
ADMIN_PAGE_ROUTES = ("/admin", "/login")

# Favicon 設定
FAVICON_ROUTE = "/favicon.ico"

# 防爬蟲：本服務不需要被搜尋引擎或 AI 爬蟲收錄（取件頁、自拍頁、後台皆含活動照片或個資）
ROBOTS_TXT_ROUTE = "/robots.txt"
ROBOTS_TXT_BODY = "User-agent: *\nDisallow: /\n"
# 所有回應都帶上，避免取件連結被轉貼到公開網頁後遭收錄或留下快取副本；
# 不影響 LINE、Facebook 等聊天軟體的連結預覽（它們不看這個標頭）。
X_ROBOTS_TAG = "noindex, nofollow, noarchive, noimageindex"
ADMIN_FAVICON_ROUTE = f"{API_ADMIN_PREFIX}/favicon"
ADMIN_FAVICON_STATUS_ROUTE = f"{API_ADMIN_PREFIX}/favicon-status"
FAVICON_FILE = STORAGE_DIR / "favicon.ico"
FAVICON_MEDIA_TYPE = "image/x-icon"
FAVICON_UPLOAD_EXTENSIONS = (".ico", ".png")
FAVICON_ICO_SIZES = (16, 32, 48, 64, 128, 256)  # 上傳 PNG 時產生的 ICO 尺寸
MAX_FAVICON_PNG_DIMENSION = 4096
# iPhone／iPad 加入主畫面的圖示：由網站圖示產生，不另外存檔。路由涵蓋各種尺寸與 -precomposed 的檔名
APPLE_TOUCH_ICON_ROUTES = ("/apple-touch-icon.png", "/apple-touch-icon{variant}.png")
APPLE_TOUCH_ICON_SIZE = 180
APPLE_TOUCH_ICON_BACKGROUND = (255, 255, 255)  # iPhone 會把透明處塗黑，先墊白底
# 圖片上傳：只讓 Pillow 用這些解碼器開檔（部分手機的 MPO 多圖 JPEG 由 JPEG 解碼器處理）
PHOTO_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")
BG_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")
COMPOSITE_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")
BG_MAX_WIDTH = 1920
# 後台上傳圖片的像素上限：JPEG 能在解碼時縮小，其他格式必須整張展開（每百萬像素約 3–4 MB 記憶體）
MAX_UPLOAD_JPEG_PIXELS = 170_000_000
MAX_UPLOAD_FULL_DECODE_PIXELS = 50_000_000
MAX_FAVICON_SIZE_BYTES = 1 * 1024 * 1024
MAX_FAVICON_DIMENSION = 256

# 最高管理者帳號：可改任何人密碼，且不可被刪除
SUPER_ADMIN_USERNAME = "admin"

# 靜態檔案掛載路由
STATIC_INCOMING_ROUTE = "/static/incoming"
STATIC_BG_ROUTE = "/static/bg"

# 底圖與帳號設定
BG_DIR = STORAGE_DIR / "bg"
# 新帳號的名稱規則；舊帳號不受影響，仍可登入、改密碼與刪除
ACCOUNT_NAME_PATTERN = re.compile(r"[A-Za-z0-9_.\-\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,32}")
ACCOUNTS_FILE = STORAGE_DIR / "accounts.json"
SESSION_COOKIE_NAME = "pb_session"
SESSION_IDLE_TTL_HOURS = 8
SESSION_MAX_TTL_HOURS = 24
SESSION_COOKIE_MAX_AGE_SECONDS = SESSION_MAX_TTL_HOURS * 3600
INITIAL_ADMIN_PASSWORD = os.getenv("PB_INITIAL_ADMIN_PASSWORD", "").strip()
INITIAL_ADMIN_PASSWORD_MIN_LENGTH = 12
ACCOUNT_PASSWORD_MIN_LENGTH = 12

# ngrok 設定（無法取得實際監聽 port 時的備援值）
NGROK_DEFAULT_PORT = int(os.getenv("PORT", "8000"))

# LINE BOT 設定
LINE_CONFIG_FILE = STORAGE_DIR / "line_config.json"
PHOTO_CODES_FILE = STORAGE_DIR / "photo_codes.json"
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "")

# ngrok 設定（token 儲存於此，優先序低於環境變數 NGROK_AUTHTOKEN）
NGROK_CONFIG_FILE = STORAGE_DIR / "ngrok_config.json"
# ngrok Traffic Policy（後台編輯的原始 YAML，保留註解；啟動隧道時套用）
NGROK_TRAFFIC_POLICY_FILE = STORAGE_DIR / "ngrok_traffic_policy.yml"
NGROK_TRAFFIC_POLICY_MAX_BYTES = 64 * 1024
NGROK_TRAFFIC_POLICY_MAX_RULES = 200
# ngrok 依連線類型使用的階段；HTTP endpoint 三個都能用
NGROK_TRAFFIC_POLICY_PHASES = ("on_tcp_connect", "on_http_request", "on_http_response")

# Cloudflare Tunnel（cloudflared）設定：模式、Tunnel Token、公開網域。
# Token 優先序低於環境變數 CLOUDFLARE_TUNNEL_TOKEN；公開網域可用 CLOUDFLARE_TUNNEL_HOSTNAME 鎖定。
CLOUDFLARE_CONFIG_FILE = STORAGE_DIR / "cloudflare_tunnel.json"
# 後台「下載 cloudflared」存放處（storage 以外，不進備份）；PATH 或 CLOUDFLARED_PATH 有就不需下載
CLOUDFLARED_BIN_DIR = Path(os.getenv("CLOUDFLARED_BIN_DIR", str(BASE_DIR / "bin"))).resolve()
CLOUDFLARE_TUNNEL_MODES = ("quick", "token")
CLOUDFLARE_TOKEN_INPUT_MAX_LENGTH = 8192   # 可貼整段 cloudflared 安裝指令，只取最後的 Token
CLOUDFLARE_HOSTNAME_INPUT_MAX_LENGTH = 300

# 外網通道自動恢復（tunnels.py）：記住通道是否應該執行，重開或意外中斷後自動啟動
TUNNEL_STATE_FILE = STORAGE_DIR / "tunnel_state.json"
TUNNEL_CHECK_INTERVAL_SECONDS = 5  # 多久檢查一次通道是否還在
# 第幾次重試前等幾秒；全部失敗後停止並在總覽警告（合計約 30 分鐘）
TUNNEL_RETRY_DELAYS_SECONDS = (5, 15, 30, 60, 120, 300, 300, 300, 300, 300)
TUNNEL_STABLE_SECONDS = 60  # 恢復後連續正常這麼久，才把重試次數歸零（避免一啟動就斷的通道無止盡重試）
CLOUDFLARE_READY_TIMEOUT_SECONDS = 2  # 向本機 cloudflared 查詢連線狀態的等待時間
API_ADMIN_TUNNEL_STATUS_ROUTE = f"{API_ADMIN_PREFIX}/tunnel/status"

INCOMING_PAGE_SIZE_DEFAULT = 24  # 後台照片列表每頁張數
INCOMING_PAGE_SIZE_MAX = 200
INCOMING_DELETE_MAX = 500           # 後台一次最多刪除幾張選取的照片
THUMB_DIR = STORAGE_DIR / "thumbs"
FONTS_DIR  = STORAGE_DIR / "fonts"
FONTS_META_FILE = STORAGE_DIR / "fonts_meta.json"

# 公開相簿設定
GALLERY_CONFIG_FILE = STORAGE_DIR / "gallery_config.json"
# 公開相簿預設關閉：開啟後所有照片（含客人自拍）都會出現在首頁，需由管理員確認告知後再開
GALLERY_CONFIG_DEFAULTS: dict = {
    "enabled": False,
    "watermark_text": "風嶺拍貼機",
}
GALLERY_WATERMARK_MAX_LENGTH = 40

# 不放進公開相簿的照片（檔名清單）
GALLERY_HIDDEN_FILE = STORAGE_DIR / "gallery_hidden.json"

# 活動統計（拍攝數、取件數、模板使用次數）
PHOTO_STATS_FILE = STORAGE_DIR / "photo_stats.json"
API_ADMIN_STATS_ROUTE = f"{API_ADMIN_PREFIX}/stats"

# 系統公告設定
ANNOUNCEMENT_CONFIG_FILE = STORAGE_DIR / "announcement_config.json"
ANNOUNCEMENT_CONFIG_DEFAULTS: dict = {
    "enabled": False,
    "content": "",
}
MAX_ANNOUNCEMENT_TEXT_LENGTH = 800

# 記錄公開縮圖所用浮水印字型；字型改變時啟動會清除舊縮圖快取
WM_FONT_MARKER_NAME = "wm_font.marker"

# 浮水印字型候選（依序嘗試；需含 CJK 字形才能顯示繁體中文）
WM_FONT_CANDIDATES: tuple = (
    r"C:\Windows\Fonts\msjh.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\mingliu.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\meiryo.ttc",
    r"C:\Windows\Fonts\msgothic.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)

# 首頁文字設定
INDEX_TEXT_FILE = STORAGE_DIR / "index_text.json"
INDEX_TEXT_DEFAULTS = {
    "main_title": "風嶺",
    "subtitle": "拍貼機",
    "middle_text": "CCIT · PHOTO STUDIO",
    "font": "Noto Sans JP",
    # 首頁雪花特效：auto = 只在 12/1～1/6（訪客裝置的日期）顯示；on = 一律顯示；off = 關閉
    "snow_effect": "auto",
}
# 首頁文字的字數上限：欄位 → (畫面上的名稱, 上限)
INDEX_TEXT_LIMITS = {"main_title": ("主標題", 30), "subtitle": ("副標題", 30), "middle_text": ("中段文字", 60)}
SNOW_EFFECT_MODES = ("auto", "on", "off")

# 靜態字型路由
STATIC_FONTS_ROUTE = "/static/fonts"

# Google 字型清單（與前端 admin.html 的 optgroup 保持同步）
GOOGLE_FONTS = {
    "Noto Sans JP", "Noto Serif JP", "M PLUS Rounded 1c",
    "Zen Kaku Gothic New", "Shippori Mincho",
}

# 自訂字型支援格式
SUPPORTED_FONT_EXTS: dict[str, str] = {
    ".ttf": "truetype",
    ".otf": "opentype",
    ".woff": "woff",
    ".woff2": "woff2",
}

# 字型檔案上傳大小限制
# 上傳時核對檔頭，避免把其他檔案改副檔名後公開出去（TTF 與 OTF 副檔名常混用）
_SFNT_SIGNATURES = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")
FONT_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    ".ttf": _SFNT_SIGNATURES, ".otf": _SFNT_SIGNATURES, ".woff": (b"wOFF",), ".woff2": (b"wOF2",),
}
MAX_FONT_SIZE_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_FONT_UPLOAD_FILES = 5

# HTTP body limits include multipart boundaries and request metadata.
DEFAULT_REQUEST_BODY_LIMIT_BYTES = 1 * 1024 * 1024
MULTIPART_OVERHEAD_LIMIT_BYTES = 1 * 1024 * 1024
MIN_FREE_STORAGE_BYTES = int(os.getenv("MIN_FREE_STORAGE_BYTES", str(100 * 1024 * 1024)))
# 剩餘空間低於此值時，後台總覽先提醒；低於 MIN_FREE_STORAGE_BYTES 才會暫停受理自拍
LOW_STORAGE_WARNING_BYTES = int(os.getenv("LOW_STORAGE_WARNING_BYTES", str(2 * 1024 ** 3)))

# 安全設定
# 設 SECURE_COOKIES=true 可在 HTTPS 環境（如 ngrok）下強制 secure cookie
def _environment_flag(name: str) -> bool:
    value = os.getenv(name, "false").strip().lower()
    if value not in ("true", "false", "1", "0"):
        raise ValueError(f"{name} must be true or false")
    return value in ("true", "1")


SECURE_COOKIES = _environment_flag("SECURE_COOKIES")
PRODUCTION_MODE = _environment_flag("PRODUCTION_MODE")
ADMIN_ALLOWED_NETWORKS = tuple(
    ipaddress.ip_network(value.strip(), strict=False)
    for value in os.getenv("ADMIN_ALLOWED_NETWORKS", "").split(",")
    if value.strip()
)
CSRF_COOKIE_NAME = "pb_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_TOKEN_BYTES = 32
CSRF_TRUSTED_ORIGINS = tuple(
    value.strip().rstrip("/")
    for value in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",")
    if value.strip()
)
for origin in CSRF_TRUSTED_ORIGINS:
    parsed = urlsplit(origin)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("CSRF_TRUSTED_ORIGINS must contain exact HTTP(S) origins")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("CSRF_TRUSTED_ORIGINS contains an invalid port") from exc
# 設 ENABLE_API_DOCS=true 才開放 /api/docs、/api/openapi.json（預設關閉）
ENABLE_API_DOCS: bool = os.getenv("ENABLE_API_DOCS", "false").lower() == "true"

# 登入速率限制（IP 維度，防止分散式暴力破解）
LOGIN_RATE_LIMIT: int = int(os.getenv("LOGIN_RATE_LIMIT", "10"))   # 每個 IP 每分鐘最多 N 次
LOGIN_RATE_WINDOW: int = 60  # 秒

# 公開瀏覽速率限制（IP 維度）：取件查詢／照片、自拍頁版型各自計數，共用同一個上限。
# 活動現場的客人常共用 Wi-Fi（同一個對外 IP），一次取件約 4 個請求、開一次自拍頁約「1 + 版型數」個請求，
# 所以上限只用來擋異常大量請求；防止猜取件碼靠下方的 PICKUP_FAIL_*（只計錯誤次數）。
PUBLIC_RATE_LIMIT: int = int(os.getenv("PUBLIC_RATE_LIMIT", "300"))  # 每個 IP 每分鐘最多 N 次
PUBLIC_RATE_WINDOW = 60  # 秒
# LINE Bot 每位使用者查詢取件碼的次數上限（LINE 通道不經過網頁端的 IP 速率限制）
LINE_CODE_RATE_LIMIT = 10
LINE_CODE_RATE_WINDOW = 60  # 秒
LINE_RATE_TRACKED_USERS_MAX = 10_000
LINE_API_TIMEOUT_SECONDS = 10  # 呼叫 LINE API 最多等幾秒

# 網頁取件：在 /pickup 輸入取件碼領取照片（不經 LINE）
PICKUP_PAGE_ROUTE = "/pickup"
API_PICKUP_ROUTE = "/api/pickup"
# 取件碼字元表（移除易混淆字元 0/O/1/I）與長度：一般 6 碼，碰撞過多時才用 8 碼
PICKUP_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PICKUP_CODE_LENGTHS = (6, 8)
# 輸入框與 API 接受的原始字串長度上限（含使用者多打的空白與連字號；超過直接拒絕，不做任何處理）
PICKUP_CODE_INPUT_MAX_LENGTH = 32
# 使用者常多打的分隔字元（空白、Tab、連字號與全形空白／破折號），正規化時移除
PICKUP_CODE_SEPARATORS = " \t-\u3000\uff0d\u2010\u2011\u2012\u2013\u2014"
# 429 回應附上的原因，頁面依此分開說明：輸入錯誤太多次／使用人數較多／來源被掃描偵測封鎖
RATE_LIMIT_REASON_HEADER = "X-Limit-Reason"
RATE_LIMIT_REASON_WRONG_CODES = "wrong-codes"
RATE_LIMIT_REASON_BUSY = "busy"
RATE_LIMIT_REASON_SCAN = "blocked"
PICKUP_NOT_FOUND_DETAIL = "找不到照片，請確認取件碼是否正確"
# 取件碼「猜錯」鎖定：同一來源 IP（IPv6 以 /64 計）在時間內輸入錯誤達門檻，暫停該來源的所有取件查詢。
# 只算錯誤次數：正常客人輸入正確取件碼後載入縮圖、下載原圖都不會累計。
PICKUP_FAIL_LIMIT = int(os.getenv("PICKUP_FAIL_LIMIT", "30"))
PICKUP_FAIL_WINDOW_SECONDS = int(os.getenv("PICKUP_FAIL_WINDOW_SECONDS", "600"))
PICKUP_BLOCK_DURATION_SECONDS = int(os.getenv("PICKUP_BLOCK_DURATION_SECONDS", "900"))

# 敏感路徑及未匹配路由的掃描偵測；路徑以逗號分隔，結尾 * 表示字首。
SCAN_DETECT_WINDOW_SECONDS = int(os.getenv("SCAN_DETECT_WINDOW_SECONDS", "60"))
SCAN_BLOCK_THRESHOLD = int(os.getenv("SCAN_BLOCK_THRESHOLD", "5"))
# 不存在但也不可疑的網址（打錯字、舊連結）另外計數：客人常共用同一個 Wi-Fi IP，門檻要寬鬆得多
SCAN_NOT_FOUND_THRESHOLD = int(os.getenv("SCAN_NOT_FOUND_THRESHOLD", "30"))
SCAN_BLOCK_DURATION_SECONDS = int(os.getenv("SCAN_BLOCK_DURATION_SECONDS", "300"))
SCAN_SENSITIVE_PATHS = tuple(
    path.strip().lower().rstrip("/") for path in os.getenv(
        "SCAN_SENSITIVE_PATHS",
        "/.env,/.env.*,/.git,/wp-login.php,/wp-config.php,/actuator,"
        "/configprops,/manage/env,/debug,/api/debug,/_debug,/__debug__,"
        "/phpinfo.php,/php_info.php,/info.php,/test.php,/pi.php,/i.php,"
        "/server-status,/server-info,/graphql",
    ).split(",") if path.strip()
)
SCAN_NESTED_SENSITIVE_SUFFIXES = tuple(
    path.strip().lower().rstrip("/") for path in os.getenv(
        "SCAN_NESTED_SENSITIVE_SUFFIXES", "/.env,/.git/config,/.git/head"
    ).split(",") if path.strip()
)
SCAN_LOG_PATH_MAX_LENGTH = 160
SCAN_LOG_KEY_BYTES = 16
SCAN_LOG_DIGEST_BYTES = 8
SCAN_IGNORED_404_PREFIXES = ("/.well-known",)
# 瀏覽器與手機系統自己會要的檔案（圖示、網站資訊），不是使用者輸入的網址，沒有也不計數
SCAN_IGNORED_404_PATTERN = (
    r"/(?:apple-touch-icon|favicon|android-chrome|mstile)[^/]*\.(?:png|ico|svg)"
    r"|/(?:manifest\.json|site\.webmanifest|browserconfig\.xml|sitemap\.xml|ads\.txt|security\.txt|sw\.js|service-worker\.js)"
)
if min(SCAN_DETECT_WINDOW_SECONDS, SCAN_BLOCK_THRESHOLD, SCAN_NOT_FOUND_THRESHOLD, SCAN_BLOCK_DURATION_SECONDS) <= 0:
    raise ValueError("SCAN_DETECT_WINDOW_SECONDS, SCAN_BLOCK_THRESHOLD, SCAN_NOT_FOUND_THRESHOLD "
                     "and SCAN_BLOCK_DURATION_SECONDS must be positive")
if MIN_FREE_STORAGE_BYTES < 0 or MAX_FONT_UPLOAD_FILES <= 0:
    raise ValueError("MIN_FREE_STORAGE_BYTES must be non-negative and MAX_FONT_UPLOAD_FILES must be positive")
if LOW_STORAGE_WARNING_BYTES < 0:
    raise ValueError("LOW_STORAGE_WARNING_BYTES must be non-negative")
if any(not path.startswith("/") or path == "/" or "*" in path[:-1] or path == "/*"
       for path in SCAN_SENSITIVE_PATHS):
    raise ValueError("SCAN_SENSITIVE_PATHS entries must be absolute paths with an optional trailing *")
if any(not path.startswith("/") or not path or "*" in path or "//" in path
       or any(part in (".", "..") for part in path.split("/"))
       for path in SCAN_NESTED_SENSITIVE_SUFFIXES):
    raise ValueError("SCAN_NESTED_SENSITIVE_SUFFIXES entries must be normalized absolute paths")

# 可信任的反向代理 IP（逗號分隔；設定後才信任 X-Forwarded-For；空白＝不信任任何代理）
# 範例：TRUSTED_PROXY_IPS=127.0.0.1,::1
_trusted_proxy_env = os.getenv("TRUSTED_PROXY_IPS", "")
TRUSTED_PROXY_IPS: set = {ip.strip() for ip in _trusted_proxy_env.split(",") if ip.strip()}

# 模板合成 / 客戶自拍設定
TEMPLATES_DIR = STORAGE_DIR / "templates"
TEMPLATES_META_FILE = STORAGE_DIR / "templates.json"
SELFIE_CONFIG_FILE = STORAGE_DIR / "selfie_config.json"
SELFIE_CONFIG_DEFAULTS: dict = {
    "enabled": False,
    # 共用裝置（/app?kiosk=1）閒置多久後自動回到開始畫面
    "kiosk_idle_seconds": 60,
    # 自拍頁的「照片使用說明」；空字串 = 使用頁面內建的說明（中英文）
    "privacy_notice": "",
}
SELFIE_KIOSK_IDLE_MIN_SECONDS = 20
SELFIE_KIOSK_IDLE_MAX_SECONDS = 600
SELFIE_PRIVACY_NOTICE_MAX_LENGTH = 500
API_CUSTOMER_PREFIX = "/api/v1/customer"
SELFIE_PAGE_ROUTE = "/app"
# 前台（自拍／取件／照片頁）共用的深淺色模式片段：模板 <head> 內放佔位符，由 main._with_public_theme() 換成片段內容
PUBLIC_THEME_PARTIAL = "partials/public_theme.html"
PUBLIC_THEME_PLACEHOLDER = "<!-- __PB_PUBLIC_THEME__ -->"
QR_CODE_GENERATOR_PLACEHOLDER = "__QR_CODE_GENERATOR__"
PAGE_MARKER_PREFIX = "__PB_"
# 含有這些標記的 <script> 是第三方程式，壓縮時原樣保留（要留下全域名稱與授權聲明）
PAGE_VERBATIM_MARKERS = ("__PB_INCLUDE__ vendor/", QR_CODE_GENERATOR_PLACEHOLDER)
TEMPLATE_ID_PREFIX = "tpl_"
TEMPLATE_MAX_BYTES = 20 * 1024 * 1024     # 模板 PNG 大小上限
TEMPLATE_MAX_PIXELS = 36_000_000          # 模板像素上限（防 decompression bomb）
TEMPLATE_MAX_SLOTS = 12                   # 單一模板槽位數上限
TEMPLATE_NAME_MAX_LENGTH = 40             # 模板名稱長度上限
TEMPLATE_ALPHA_THRESHOLD = 10             # alpha <= 此值視為透明
TEMPLATE_MAX_RUNS = 200_000               # 透明連續區段上限（防止紋理型 alpha 拖垮偵測）
TEMPLATE_MIN_SLOT_AREA = 400              # 小於此面積（px）的透明區域視為雜訊
COMPOSITE_MAX_UPLOAD_BYTES = 12 * 1024 * 1024   # 客戶單張自拍大小上限
# 單張照片像素上限：JPEG 會在解碼時直接縮小（draft），不會展開成原尺寸，
# 所以可以接受 1 億像素級的高階手機原圖；需低於 Pillow 自身的炸彈防護門檻（約 1.79 億）
COMPOSITE_MAX_PHOTO_PIXELS = 170_000_000
# PNG／WebP 等無法縮小解碼的格式必須完整展開，上限較低（自拍頁一律送 JPEG）
COMPOSITE_MAX_FULL_DECODE_PIXELS = 25_000_000
# 單一請求所有照片原始像素總和上限（最後一道防線，限制解碼 CPU 時間）
COMPOSITE_MAX_REQUEST_PIXELS = 600_000_000
# 照片縮到槽位尺寸的幾倍後才合成（保留裁切與縮放的畫質餘裕）
COMPOSITE_SLOT_OVERSAMPLE = 2
COMPOSITE_MAX_CONCURRENCY = 2                   # 同時合成的工作數
COMPOSITE_JPEG_QUALITY = 92
COMPOSITE_DEFAULT_POSITION = (0.5, 0.5)         # 照片超出相片框時的裁切位置（0～1）；預設置中
MAX_COMPOSITE_REQUEST_BYTES = (
    TEMPLATE_MAX_SLOTS * COMPOSITE_MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_LIMIT_BYTES
)
MAX_STANDARD_UPLOAD_REQUEST_BYTES = MAX_FILE_SIZE_BYTES + MULTIPART_OVERHEAD_LIMIT_BYTES
MAX_FAVICON_REQUEST_BYTES = MAX_FAVICON_SIZE_BYTES + MULTIPART_OVERHEAD_LIMIT_BYTES
MAX_FONT_BATCH_REQUEST_BYTES = (
    MAX_FONT_UPLOAD_FILES * MAX_FONT_SIZE_BYTES + MULTIPART_OVERHEAD_LIMIT_BYTES
)
MAX_TEMPLATE_REQUEST_BYTES = TEMPLATE_MAX_BYTES + MULTIPART_OVERHEAD_LIMIT_BYTES
SELFIE_RATE_LIMIT = int(os.getenv("SELFIE_RATE_LIMIT", "20"))  # 每個 IP 每分鐘最多合成 N 次
SELFIE_RATE_WINDOW = 60  # 秒

THUMB_MAX_CONCURRENCY = 2       # 同時生成縮圖的工作數（避免 CPU / 記憶體暴衝）
THUMB_SIZE = 480                # 縮圖最長邊（px）
WS_SEND_TIMEOUT = 5.0           # WebSocket 單一連線送出逾時（秒），逾時視為死連線
GALLERY_PAGE_SIZE = 60           # /api/gallery 一次回傳幾張
GALLERY_PAGE_MAX = 200           # 呼叫端可指定的上限
GALLERY_LIST_TTL = 5.0          # /api/gallery 檔案列表記憶體快取秒數
PERF_SAMPLE_INTERVAL = 5.0      # 效能取樣間隔（秒）
PERF_HISTORY_SIZE = 120         # 保留取樣數（約 10 分鐘）
STATIC_CACHE_CONTROL = "public, max-age=3600"  # 字型靜態檔快取
BG_CACHE_CONTROL = "no-cache"   # 底圖：瀏覽器可快取，使用前以 ETag 確認（未變更回 304）
THUMB_CACHE_CONTROL = "private, max-age=86400"     # 照片縮圖：只存在該瀏覽器，一天內不必重新驗證
TEMPLATE_CACHE_CONTROL = "private, max-age=3600"   # 模板預覽
INCOMING_CACHE_CONTROL = "private, no-cache"       # 原始照片：私人快取，使用前以 ETag 確認
PRIVATE_NO_STORE_PREFIXES = ("/api/admin", "/api/auth")  # 未自訂快取規則的回應一律 no-store
GZIP_MINIMUM_SIZE = 1024
GZIP_EXCLUDED_CONTENT_TYPES = (
    "text/event-stream", "application/zip", "application/gzip", "application/x-gzip",
    "application/octet-stream", "image/jpeg", "image/png", "image/webp", "image/gif",
    "image/x-icon", "image/vnd.microsoft.icon", "font/ttf", "font/otf", "font/woff", "font/woff2",
)

# 後台加密備份
# 每份備份使用專屬的隨機金鑰，與備份一起下載成 .pbkey 金鑰檔；伺服器不保存金鑰。
# 建立備份時的暫存目錄（必須在 storage 之外）；預設為 backend/backup_work
BACKUP_WORK_DIR = Path(os.getenv("BACKUP_WORK_DIR", str(BASE_DIR / "backup_work"))).resolve()
BACKUP_KEY_FILE_EXTENSION = ".pbkey"
BACKUP_KEY_MEDIA_TYPE = "application/json"
BACKUP_KEY_FILE_MAX_BYTES = 4096
BACKUP_FILE_EXTENSION = ".pbbak"
BACKUP_FILENAME_PREFIX = "photobooth-backup"
BACKUP_DOWNLOAD_TTL_SECONDS = 30 * 60   # 建好的備份檔與金鑰保留多久；每次下載結束後重新計算
BACKUP_FREE_SPACE_MARGIN_BYTES = 256 * 1024 * 1024
# 高敏感資料：帳號密碼雜湊、LINE 憑證、ngrok token / 網域設定與 Traffic Policy、Cloudflare Tunnel Token
# （Traffic Policy 可放 basic-auth 帳密、OAuth client secret 等明文憑證，與 ngrok 設定視為同一組）
BACKUP_SENSITIVE_FILES = tuple(
    path.relative_to(STORAGE_DIR).as_posix()
    for path in (ACCOUNTS_FILE, LINE_CONFIG_FILE, NGROK_CONFIG_FILE, NGROK_TRAFFIC_POLICY_FILE,
                 CLOUDFLARE_CONFIG_FILE)
)
API_ADMIN_BACKUP_ROUTE = f"{API_ADMIN_PREFIX}/backup"
BACKUP_PASSWORD_MAX_LENGTH = 256
BACKUP_MEDIA_TYPE = "application/octet-stream"
# 備份建立中執行會改動 storage 的管理操作時：先回 409 警告，admin 帶此標頭確認後才執行，操作成功後停止備份
BACKUP_CANCEL_CONFIRM_HEADER = "X-Backup-Cancel-Confirm"
# 不影響備份內容、建立中仍可直接執行的管理端狀態變更（字首比對）
BACKUP_GUARD_EXEMPT_PREFIXES = (
    API_ADMIN_BACKUP_ROUTE,
    f"{API_ADMIN_PREFIX}/restore/previous/",
    f"{API_ADMIN_PREFIX}/ngrok/start",
    f"{API_ADMIN_PREFIX}/ngrok/stop",
    f"{API_ADMIN_PREFIX}/ngrok/traffic-policy/validate",  # 只檢查內容，不寫入 storage
    f"{API_ADMIN_PREFIX}/cloudflare/start",
    f"{API_ADMIN_PREFIX}/cloudflare/stop",
    f"{API_ADMIN_PREFIX}/cloudflare/install",  # 下載到 CLOUDFLARED_BIN_DIR（storage 以外）
    f"{API_ADMIN_PREFIX}/open-incoming-folder",
)
BACKUP_HOUSEKEEPING_INTERVAL_SECONDS = 60   # 逾時備份與待還原檔的背景清除間隔

# 後台上傳還原
API_ADMIN_RESTORE_ROUTE = f"{API_ADMIN_PREFIX}/restore"
API_ADMIN_RESTORE_UPLOAD_ROUTE = f"{API_ADMIN_RESTORE_ROUTE}/upload"
API_ADMIN_RESTORE_STATUS_ROUTE = f"{API_ADMIN_RESTORE_ROUTE}/status"
BACKUP_RESTORE_MAX_UPLOAD_BYTES = int(os.getenv("BACKUP_RESTORE_MAX_UPLOAD_BYTES", str(50 * 1024 ** 3)))
# 從開始上傳備份檔起算，必須在此時限內上傳完備份檔並送出金鑰檔，逾時即刪除上傳檔
BACKUP_RESTORE_WINDOW_SECONDS = int(os.getenv("BACKUP_RESTORE_WINDOW_SECONDS", str(60 * 60)))
BACKUP_RESTORE_UPLOAD_TTL_SECONDS = 30 * 60      # 驗證完成後等待確認的時限
BACKUP_RESTORE_DRAIN_SECONDS = 15                # 維護模式等待進行中請求結束的上限；超過就取消還原
BACKUP_RESTORE_RETRY_AFTER_SECONDS = 60
BACKUP_RESTORE_FILENAME_HEADER = "X-Backup-Filename"
BACKUP_UPLOAD_WRITE_CHUNK_BYTES = 4 * 1024 * 1024
if BACKUP_RESTORE_WINDOW_SECONDS <= 0:
    raise ValueError("BACKUP_RESTORE_WINDOW_SECONDS must be positive")

# 後台「系統參數」：可在管理頁即時調整的設定（僅 admin）。
# 優先序：有設定對應環境變數時以環境變數為準，後台顯示為唯讀；否則使用 SYSTEM_SETTINGS_FILE，最後才是預設值。
# 上下限只約束後台輸入（環境變數沿用上方既有檢查）；ui_scale 是後台顯示單位換算（例如位元組 → MB）。
SYSTEM_SETTINGS_FILE = STORAGE_DIR / "system_settings.json"
API_ADMIN_SYSTEM_SETTINGS_ROUTE = f"{API_ADMIN_PREFIX}/system-settings"
API_ADMIN_LOGS_ROUTE = f"{API_ADMIN_PREFIX}/logs"
API_ADMIN_LOGS_DOWNLOAD_ROUTE = f"{API_ADMIN_PREFIX}/logs/download"
# label、unit 與後台畫面相同，錯誤訊息用它們說明是哪一欄（tests 會比對畫面文字）
SYSTEM_SETTING_SPECS = (
    {"key": "login_rate_limit", "label": "登入速率限制", "unit": "次／分鐘", "env": "LOGIN_RATE_LIMIT", "kind": "int",
     "default": LOGIN_RATE_LIMIT, "min": 5, "max": 100, "ui_scale": 1},
    {"key": "selfie_rate_limit", "label": "自拍合成速率限制", "unit": "次／分鐘", "env": "SELFIE_RATE_LIMIT", "kind": "int",
     "default": SELFIE_RATE_LIMIT, "min": 1, "max": 120, "ui_scale": 1},
    {"key": "public_rate_limit", "label": "取件與自拍頁瀏覽上限", "unit": "次／分鐘", "env": "PUBLIC_RATE_LIMIT", "kind": "int",
     "default": PUBLIC_RATE_LIMIT, "min": 30, "max": 5000, "ui_scale": 1},
    {"key": "pickup_fail_limit", "label": "取件碼錯誤上限", "unit": "次", "env": "PICKUP_FAIL_LIMIT", "kind": "int",
     "default": PICKUP_FAIL_LIMIT, "min": 3, "max": 100, "ui_scale": 1},
    {"key": "pickup_fail_window_seconds", "label": "取件碼錯誤計算時間", "unit": "分鐘", "env": "PICKUP_FAIL_WINDOW_SECONDS", "kind": "int",
     "default": PICKUP_FAIL_WINDOW_SECONDS, "min": 60, "max": 24 * 60 * 60, "ui_scale": 60},
    {"key": "pickup_block_duration_seconds", "label": "取件暫停時間", "unit": "分鐘", "env": "PICKUP_BLOCK_DURATION_SECONDS", "kind": "int",
     "default": PICKUP_BLOCK_DURATION_SECONDS, "min": 60, "max": 24 * 60 * 60, "ui_scale": 60},
    {"key": "scan_detect_window_seconds", "label": "掃描偵測時間", "unit": "秒", "env": "SCAN_DETECT_WINDOW_SECONDS", "kind": "int",
     "default": SCAN_DETECT_WINDOW_SECONDS, "min": 10, "max": 3600, "ui_scale": 1},
    {"key": "scan_block_threshold", "label": "掃描封鎖門檻", "unit": "次", "env": "SCAN_BLOCK_THRESHOLD", "kind": "int",
     "default": SCAN_BLOCK_THRESHOLD, "min": 2, "max": 100, "ui_scale": 1},
    {"key": "scan_not_found_threshold", "label": "不存在網址的上限", "unit": "次", "env": "SCAN_NOT_FOUND_THRESHOLD", "kind": "int",
     "default": SCAN_NOT_FOUND_THRESHOLD, "min": 5, "max": 1000, "ui_scale": 1},
    {"key": "scan_block_duration_seconds", "label": "掃描封鎖時間", "unit": "秒", "env": "SCAN_BLOCK_DURATION_SECONDS", "kind": "int",
     "default": SCAN_BLOCK_DURATION_SECONDS, "min": 30, "max": 24 * 60 * 60, "ui_scale": 1},
    {"key": "min_free_storage_bytes", "label": "暫停自拍的剩餘空間", "unit": "MB", "env": "MIN_FREE_STORAGE_BYTES", "kind": "int",
     "default": MIN_FREE_STORAGE_BYTES, "min": 0, "max": 1024 ** 4, "ui_scale": 1024 * 1024},
    {"key": "low_storage_warning_bytes", "label": "磁碟空間提醒值", "unit": "MB", "env": "LOW_STORAGE_WARNING_BYTES", "kind": "int",
     "default": LOW_STORAGE_WARNING_BYTES, "min": 0, "max": 1024 ** 4, "ui_scale": 1024 * 1024},
    {"key": "backup_restore_window_seconds", "label": "還原上傳時限", "unit": "分鐘", "env": "BACKUP_RESTORE_WINDOW_SECONDS", "kind": "int",
     "default": BACKUP_RESTORE_WINDOW_SECONDS, "min": 5 * 60, "max": 24 * 60 * 60, "ui_scale": 60},
    {"key": "log_level", "label": "日誌等級", "env": "LOG_LEVEL", "kind": "choice",
     "default": LOG_LEVEL, "choices": LOG_LEVEL_CHOICES},
    # 清單型設定：password=True 表示儲存時須重新輸入密碼（會影響誰能進入後台或讀取 API）
    {"key": "admin_allowed_networks", "label": "管理員 IP 白名單", "env": "ADMIN_ALLOWED_NETWORKS", "kind": "list", "item": "network",
     "default": tuple(str(network) for network in ADMIN_ALLOWED_NETWORKS), "max_items": 64, "password": True},
    {"key": "csrf_trusted_origins", "label": "額外信任的後台網址", "env": "CSRF_TRUSTED_ORIGINS", "kind": "list", "item": "origin",
     "default": CSRF_TRUSTED_ORIGINS, "max_items": 32, "password": True},
    {"key": "cors_origins", "label": "允許跨來源讀取的網址（CORS）", "env": "CORS_ORIGINS", "kind": "list", "item": "origin",
     "default": tuple(CORS_ORIGINS), "max_items": 32, "password": True},
    {"key": "scan_sensitive_paths", "label": "敏感路徑", "env": "SCAN_SENSITIVE_PATHS", "kind": "list", "item": "scan_path",
     "default": SCAN_SENSITIVE_PATHS, "max_items": 200},
    {"key": "scan_nested_sensitive_suffixes", "label": "巢狀敏感路徑結尾", "env": "SCAN_NESTED_SENSITIVE_SUFFIXES", "kind": "list",
     "item": "scan_suffix", "default": SCAN_NESTED_SENSITIVE_SUFFIXES, "max_items": 50},
)
SYSTEM_SETTINGS_RELOAD_INTERVAL_SECONDS = 5   # 偵測設定檔被外部修改（settings_cli）的間隔
# 後台存取相關設定：設錯被擋在後台外時，可在伺服器上以 python -m app.settings_cli reset-access 清除
SYSTEM_ACCESS_SETTING_KEYS = ("admin_allowed_networks", "csrf_trusted_origins", "cors_origins")
# 這些標頭代表請求經過反向代理或通道（含 ngrok、Cloudflare Tunnel）；有任何一個就不算「在伺服器本機直接開啟」
DIRECT_LOCAL_PROXY_HEADERS = (
    "x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host", "cf-connecting-ip", "cf-ray",
)
# Cloudflare 邊緣送給 origin 的訪客 IP（只有一個值）；只在連線來自可信代理且沒有 X-Forwarded-For 時採用
CLOUDFLARE_CLIENT_IP_HEADER = "cf-connecting-ip"
# 經 ssh -L 通道或在伺服器本機開啟後台時，瀏覽器網址列使用的主機名稱
LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})

# 後台「安全 → 操作紀錄」：誰、何時、從哪個 IP 做了哪個後台操作（僅 admin 可檢視）。
# 寫在 LOG_DIR（storage 以外），不進備份、不會被還原覆蓋或系統重置清除。
AUDIT_LOG_FILE_NAME = "audit.log"
AUDIT_LOG_MAX_BYTES = int(os.getenv("AUDIT_LOG_MAX_BYTES", str(2 * 1024 * 1024)))
AUDIT_LOG_BACKUP_COUNT = int(os.getenv("AUDIT_LOG_BACKUP_COUNT", "9"))
if AUDIT_LOG_MAX_BYTES < 64 * 1024:
    raise ValueError("AUDIT_LOG_MAX_BYTES must be at least 65536")
if not 1 <= AUDIT_LOG_BACKUP_COUNT <= 50:
    raise ValueError("AUDIT_LOG_BACKUP_COUNT must be between 1 and 50")
API_ADMIN_AUDIT_ROUTE = f"{API_ADMIN_PREFIX}/audit-log"
API_ADMIN_AUDIT_DOWNLOAD_ROUTE = f"{API_ADMIN_PREFIX}/audit-log/download"
# 未登入者被擋下的登入（403／429）：同一來源在這段時間內只記第一筆，避免灌滿操作紀錄
AUDIT_BLOCKED_LOGIN_INTERVAL_SECONDS = 60.0
AUDIT_VIEW_DEFAULT_LIMIT = 100
AUDIT_VIEW_MAX_LIMIT = 500
AUDIT_VIEW_QUERY_MAX_LENGTH = 100
AUDIT_LOGIN_ROUTE = f"{API_AUTH_PREFIX}/login"
# 紀錄範圍：/api/admin 與 /api/auth 底下會改變狀態的請求，加上下列會帶走資料的 GET
AUDIT_PATH_PREFIXES = (API_ADMIN_PREFIX + "/", API_AUTH_PREFIX + "/")
AUDIT_GET_ROUTES = frozenset({
    f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download",
    f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/key",
    API_ADMIN_LOGS_DOWNLOAD_ROUTE,
    API_ADMIN_AUDIT_DOWNLOAD_ROUTE,
})
# 不改變任何資料、只是檢查內容的 POST，不記錄
AUDIT_SKIP_ROUTES = frozenset({
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/traffic-policy/validate"),
})
# 已登入者被拒（401/403）、伺服器錯誤會記錄；其餘 4xx（格式錯誤、備份中 409 等）沒有實際執行，不記錄。
# 維護模式 503 是還原期間的一般擋下，也不記錄。
AUDIT_SKIP_STATUS = frozenset({503})
# 操作名稱：(方法, 路由樣板) → 顯示文字；未列出的路由以「方法 路徑」顯示（tests 會檢查每條後台路由都有名稱）
AUDIT_ACTION_LABELS = {
    ("POST", f"{API_AUTH_PREFIX}/login"): "登入",
    ("POST", f"{API_AUTH_PREFIX}/logout"): "登出",
    ("POST", f"{API_ADMIN_PREFIX}/accounts"): "新增帳號",
    ("PUT", f"{API_ADMIN_PREFIX}/accounts/password"): "修改密碼",
    ("DELETE", f"{API_ADMIN_PREFIX}/accounts"): "刪除帳號",
    ("POST", ADMIN_FAVICON_ROUTE): "上傳網站圖示",
    ("DELETE", ADMIN_FAVICON_ROUTE): "移除網站圖示",
    ("POST", f"{API_ADMIN_PREFIX}/upload-bg"): "上傳首頁底圖",
    ("DELETE", f"{API_ADMIN_PREFIX}/bg"): "移除首頁底圖",
    ("POST", f"{API_ADMIN_PREFIX}/index-text"): "修改首頁文字",
    ("POST", API_ADMIN_BACKUP_ROUTE): "建立加密備份",
    ("DELETE", f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}"): "取消或刪除備份",
    ("GET", f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download"): "下載備份檔",
    ("GET", f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/key"): "下載備份金鑰檔",
    ("POST", API_ADMIN_RESTORE_UPLOAD_ROUTE): "上傳待還原備份",
    ("POST", f"{API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/key"): "提供還原金鑰",
    ("DELETE", API_ADMIN_RESTORE_UPLOAD_ROUTE): "取消待還原備份",
    ("POST", f"{API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/confirm"): "確認還原備份",
    ("POST", f"{API_ADMIN_RESTORE_ROUTE}/previous/{{name}}/delete"): "刪除還原前資料",
    ("POST", f"{API_ADMIN_PREFIX}/gallery-settings"): "修改公開相簿設定",
    ("POST", f"{API_ADMIN_PREFIX}/announcement-settings"): "修改系統公告",
    ("POST", f"{API_ADMIN_PREFIX}/fonts"): "上傳字型",
    ("DELETE", f"{API_ADMIN_PREFIX}/fonts/{{filename}}"): "刪除字型",
    ("DELETE", f"{API_ADMIN_PREFIX}/incoming/{{filename}}"): "刪除照片",
    ("POST", f"{API_ADMIN_PREFIX}/incoming/delete"): "刪除選取的照片",
    ("DELETE", f"{API_ADMIN_PREFIX}/incoming"): "清空所有照片",
    ("PUT", f"{API_ADMIN_PREFIX}/incoming/{{filename}}/gallery"): "切換公開相簿顯示",
    ("POST", f"{API_ADMIN_PREFIX}/upload-incoming"): "上傳照片",
    ("POST", f"{API_ADMIN_STATS_ROUTE}/reset"): "活動統計歸零",
    ("POST", f"{API_ADMIN_PREFIX}/open-incoming-folder"): "開啟照片資料夾",
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/domain"): "修改 ngrok 網域",
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/token"): "修改 ngrok Token",
    ("PUT", f"{API_ADMIN_PREFIX}/ngrok/traffic-policy"): "修改 ngrok 防護規則",
    ("DELETE", f"{API_ADMIN_PREFIX}/ngrok/config"): "清除 ngrok 憑證",
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/start"): "啟動 ngrok",
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/stop"): "停止 ngrok",
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/config"): "修改 Cloudflare Tunnel 設定",
    ("DELETE", f"{API_ADMIN_PREFIX}/cloudflare/config"): "清除 Cloudflare Tunnel 憑證",
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/install"): "下載 cloudflared",
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/start"): "啟動 Cloudflare Tunnel",
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/stop"): "停止 Cloudflare Tunnel",
    ("POST", f"{API_ADMIN_PREFIX}/line/config"): "修改 LINE 設定",
    ("DELETE", f"{API_ADMIN_PREFIX}/line/config"): "清除 LINE 憑證",
    ("POST", f"{API_ADMIN_PREFIX}/line/verify"): "重新測試 LINE 憑證",
    ("POST", f"{API_ADMIN_PREFIX}/selfie-settings"): "修改自拍活動設定",
    ("POST", f"{API_ADMIN_PREFIX}/templates"): "上傳模板",
    ("POST", f"{API_ADMIN_PREFIX}/templates/{{template_id}}/slots"): "修改模板槽位",
    ("PUT", f"{API_ADMIN_PREFIX}/templates/{{template_id}}"): "編輯模板",
    ("PUT", f"{API_ADMIN_PREFIX}/templates/order"): "調整模板順序",
    ("POST", f"{API_ADMIN_PREFIX}/templates/replace-image"): "更換模板底圖",
    ("DELETE", f"{API_ADMIN_PREFIX}/templates/{{template_id}}"): "刪除模板",
    ("PUT", API_ADMIN_SYSTEM_SETTINGS_ROUTE): "修改系統參數",
    ("GET", API_ADMIN_LOGS_DOWNLOAD_ROUTE): "下載系統日誌",
    ("GET", API_ADMIN_AUDIT_DOWNLOAD_ROUTE): "下載操作紀錄",
    ("POST", f"{API_ADMIN_PREFIX}/reset"): "系統重置",
}

HEALTH_LIVE_ROUTE = "/health/live"
WS_CLOSE_SERVICE_RESTART = 1012
WS_CLOSE_TRY_AGAIN_LATER = 1013
MAINTENANCE_PAGE_HTML = (
    '<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">'
    '<meta http-equiv="refresh" content="10"><title>系統維護中</title></head>'
    "<body><p>系統正在還原資料，請稍候，頁面會自動重新整理。</p>"
    "<p>The system is restoring data. This page will refresh automatically.</p></body></html>"
)

for directory in [BG_DIR, THUMB_DIR, FONTS_DIR, TEMPLATES_DIR]:
    directory.mkdir(parents=True, exist_ok=True)
