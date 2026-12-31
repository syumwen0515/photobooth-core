"""
拍貼機配置模塊
包含所有系統級配置、常數和環境變數
"""

import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from app.environment import Environment, parse_network, parse_scan_path, parse_scan_suffix
from app.origins import normalize_origin

_env = Environment()  # 填錯的環境變數會收集起來，在檔案最後一次列出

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

# storage 的使用權（storage_lock.py）：鎖檔在 storage 旁邊，名稱是「.storage」加上這個結尾
STORAGE_LOCK_SUFFIX = ".lock"
STORAGE_LOCK_TIMEOUT_SECONDS = 3.0
STORAGE_LOCK_POLL_SECONDS = 0.1
STORAGE_LOCK_INFO_BYTES = 512  # 鎖檔開頭的說明（哪個程序、何時開始）；Windows 鎖住的是它後面的位置
RESTORE_WORK_DIR_SUFFIX = ".restore-work"  # 還原的暫存資料夾，裡面的東西只由還原建立，啟動服務時清空
RESTORE_JOURNAL_SUFFIX = ".restoring.json"  # 替換 storage 期間才存在的紀錄，中斷後依它回到還原前

# 檔案類型設定
SUPPORTED_IMAGE_FORMATS = ('.jpg', '.jpeg', '.png', '.webp')
# 相機資料夾裡看得出是照片或影片、但系統不能使用的檔案：後台總覽會列出檔名與原因（副檔名 → 原因代碼）
UNSUPPORTED_MEDIA_FORMATS = {
    **dict.fromkeys(('.heic', '.heif', '.hif', '.avif'), "heic"),
    **dict.fromkeys(('.cr2', '.cr3', '.nef', '.arw', '.raf', '.orf', '.rw2', '.dng', '.pef', '.srw'), "raw"),
    **dict.fromkeys(('.mp4', '.mov', '.avi', '.mts', '.m4v'), "video"),
    **dict.fromkeys(('.tif', '.tiff', '.bmp', '.gif', '.jxl'), "other"),
    '.incomplete': "incomplete",
}
INCOMPLETE_PHOTO_EXTENSION = ".incomplete"  # 相機沒有傳完整的照片改成這個副檔名，不發出取件碼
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
WS_MESSAGE_TYPE_PICKUP_CHANGED = "pickup_changed"

# 檔案上傳設定
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB

# 監聽服務設定
WATCHER_STABILITY_INTERVAL = 0.5  # 檢查照片檔案大小的間隔（秒）
WATCHER_STABILITY_CHECKS = 3  # 大小連續不變的檢查次數
WATCHER_STABILITY_TIMEOUT = 120.0  # 等待檔案寫入完成的最長時間（秒）
# 相機照片寫入完成後改成不重複的檔名；Windows 上同步軟體可能還占用檔案，等一下再試
INCOMING_RENAME_ATTEMPTS = 10
INCOMING_RENAME_RETRY_SECONDS = 1.0
# 相機照片讀不完整時可能只是傳輸暫停：多久重讀一次、最多讀幾次
INCOMING_READ_ATTEMPTS = 6
INCOMING_READ_RETRY_SECONDS = 5.0
# 系統自己產生的照片檔名：毫秒時間戳 + 底線（後台上傳、客戶自拍與改名後的相機照片）
INCOMING_NAME_PATTERN = r"\d{13}_"
INCOMING_STEM_MAX_LENGTH = 32
# 同一個檔名在這段時間內只通知後台一次（路由與 Watchdog 都會看到同一張照片），須長於上面的等待時間
PHOTO_ANNOUNCE_DEDUP_SECONDS = WATCHER_STABILITY_TIMEOUT + 30.0

# CORS 配置
# 若未設定環境變數則不允許任何跨來源，請透過 CORS_ORIGINS 指定允許的來源
# 允許帶 cookie 的跨來源請求，所以不接受 *：否則任何網站都能讀取已登入管理員的資料
CORS_ORIGINS = list(_env.items("CORS_ORIGINS", normalize_origin))
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "DELETE", "OPTIONS"]
CORS_ALLOW_HEADERS = ["Content-Type", "Cookie", "X-Requested-With", "X-CSRF-Token"]

# 日誌設定
LOG_LEVEL_CHOICES = ("DEBUG", "INFO", "WARNING", "ERROR")
LOG_LEVEL = _env.choice("LOG_LEVEL", "INFO", LOG_LEVEL_CHOICES)
LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"

# 後台「維護 → 系統日誌」：除了輸出到終端機／journald，另寫一份輪替日誌檔供後台檢視與下載。
# 日誌檔放在 storage 外，不會進入備份，也不會被系統重置清除；寫入前先遮蔽 Token、密碼等敏感值。
LOG_FILE_ENABLED = _env.flag("LOG_FILE_ENABLED", True)
LOG_DIR = Path(os.getenv("LOG_DIR", str(BASE_DIR / "logs"))).resolve()
LOG_FILE_NAME = "photobooth.log"
LOG_FILE_MAX_BYTES = _env.integer("LOG_FILE_MAX_BYTES", 2 * 1024 * 1024, 64 * 1024)
LOG_FILE_BACKUP_COUNT = _env.integer("LOG_FILE_BACKUP_COUNT", 5, 1, 20)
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
LOG_CACHE_IDLE_SECONDS = 600  # 多久沒有人查看日誌或操作紀錄，就釋放已讀進記憶體的內容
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
ACCOUNT_PASSWORD_MAX_LENGTH = 256
# 再次驗證時接受的長度。比新密碼的上限寬：以前沒有上限，已經設得更長的帳號才能驗證並改掉密碼
PASSWORD_INPUT_MAX_LENGTH = 4096

# 兩步驟驗證（MFA）。規格的由來見 AGENTS.md 決策表與 docs/security.md，這些數值刻意不開放在後台調整。
# 主金鑰、設定授權碼與帳號鎖檔放在這個資料夾：必須在 storage 之外，才不會和加密後的內容一起進備份
MFA_SECRETS_DIR = Path(os.path.abspath(
    os.getenv("MFA_SECRETS_DIR", "").strip() or STORAGE_DIR.resolve().parent / ".photobooth-secrets"
))
if MFA_SECRETS_DIR.resolve().is_relative_to(STORAGE_DIR.resolve()):
    _env.problems.append("MFA_SECRETS_DIR 不可放在 storage 裡面，否則主金鑰會和加密後的資料一起進備份")
MFA_KEY_FILE_NAME = "mfa-master-key.json"
MFA_SETUP_CODE_FILE_NAME = "admin-setup-code.json"
MFA_LOCK_FILE_NAME = "accounts.lock"
MFA_CREATION_LOCK_SUFFIX = ".creating"  # Windows：建立資料夾或還原期間才存在，放在受保護資料夾旁邊
MFA_TEMP_FILE_PREFIX = ".new-"
MFA_SECRET_FILE_MAX_BYTES = 64 * 1024
MFA_KEY_FORMAT_VERSION = 1
MFA_KEY_BYTES = 32              # AES-256
MFA_KEY_NONCE_BYTES = 12
ACCOUNT_LOCK_TIMEOUT_SECONDS = 5.0
ACCOUNT_LOCK_POLL_SECONDS = 0.02
ACCOUNT_FILE_RETRIES = 50 if os.name == "nt" else 1  # Windows：檔案正被另一個程序讀取或替換時稍等再試
ACCOUNT_FILE_RETRY_SECONDS = 0.02
MFA_TOTP_PERIOD_SECONDS = 30
MFA_TOTP_DIGITS = 6
MFA_TOTP_SECRET_BYTES = 20      # 160 位元，與 HMAC-SHA1 的輸出一樣長
MFA_CODE_HASH_VERSION = 1
MFA_CODE_HASH_BYTES = 32
MFA_CODE_SALT_BYTES = 16
MFA_ISSUER = "PhotoBooth"
MFA_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # 32 個字元，沒有容易混淆的 I L O U
MFA_RECOVERY_CODE_COUNT = 10
MFA_RECOVERY_CODE_LENGTH = 10   # 32^10 = 2^50
MFA_SETUP_CODE_LENGTH = 12      # 32^12 = 2^60
MFA_CODE_HASH_ITERATIONS = 600_000
MFA_CODE_HASH_MAX_WAITING = 4   # 復原碼一次只核對一個，最多再讓這麼多個請求排隊
MFA_PENDING_SECONDS = 5 * 60         # 密碼正確後，輸入驗證碼的期限
MFA_SETUP_SECONDS = 15 * 60          # 設定授權碼與「設定專用」憑證的期限
MFA_ENROLLMENT_SECONDS = 10 * 60     # 後台設定或更換手機時，尚未確認的金鑰保留多久
MFA_RECOVERY_GRANT_SECONDS = 15 * 60  # 使用復原碼後，可以更換手機一次的期限
STEP_UP_SECONDS = 10 * 60            # 再次驗證後，同一範圍免重複驗證的期限；操作不會延長
BACKUP_DOWNLOAD_GRANT_SECONDS = 60   # 再次驗證後，開始下載備份的期限；只能用一次
MFA_ATTEMPT_LIMIT = 5                # 同一來源輸錯幾次就暫停
MFA_ATTEMPT_PAUSE_SECONDS = 10 * 60
MFA_ACCOUNT_WINDOW_SECONDS = 60 * 60  # 同一帳號（所有來源合計）的計算時間與暫停時間
MFA_TOTP_ACCOUNT_LIMIT = 10
MFA_RECOVERY_ACCOUNT_LIMIT = 100
MFA_SETUP_CODE_TOTAL_LIMIT = 20       # 同一組授權碼累計輸錯幾次就作廢
MFA_ALERT_SECONDS = 24 * 60 * 60      # 總覽的安全提醒保留多久
MFA_LOW_RECOVERY_CODES = 3
MFA_COOKIE_NAME = "pb_mfa"
SESSION_CHECK_INTERVAL_SECONDS = 2.0  # 檢查閒置 WebSocket 的登入是否仍有效

# ngrok 設定（無法取得實際監聽 port 時的備援值）
NGROK_DEFAULT_PORT = _env.integer("PORT", 8000, 1, 65535)

# LINE BOT 設定
LINE_CONFIG_FILE = STORAGE_DIR / "line_config.json"
PHOTO_CODES_FILE = STORAGE_DIR / "photo_codes.json"

# 取件授權（pickup_access.py）：誰能領哪一張照片。photo_codes.json 只是副本，格式和舊版相同
PICKUP_ACCESS_FILE = STORAGE_DIR / "pickup_access.json"
PICKUP_FORMAT_VERSION = 2  # 讀得懂的最新格式。沒有用過限時取件時仍然寫 1，可以退回只認得 1 的版本
# photo_codes.json 結尾的空白，代表由取件授權產生。只是輔助：有它就知道授權紀錄是遺失；沒有時不能推論是第一次升級。舊版讀取時會忽略
PICKUP_CODES_MARK = "  "  # 不用換行：Windows 寫檔時會把它改成兩個字元
# 下面兩個放在受保護資料夾（storage 以外，不進備份）：storage 的檔案遺失或換成舊的時才看得出來
PICKUP_GUARD_FILE_NAME = "pickup-guard.json"
PICKUP_LEDGER_FILE_NAME = "pickup-ledger.json"
PICKUP_CLOCK_FILE_NAME = "pickup-clock.json"  # 最後確認的主機時間（pickup_clock.py）；第一次設定期限時才建立
PICKUP_ARRIVALS_FILE_NAME = "pickup-arrivals.json"  # 還沒有取件碼的照片到達時的場次（pickup_arrivals.py）；用過期限才建立
PICKUP_ARRIVALS_MAX_BYTES = 4 * 1024 * 1024
PICKUP_LEDGER_MAX_BYTES = 32 * 1024 * 1024  # 約 20 萬筆以上；滿了不丟棄舊紀錄，改成提醒並換用較長的取件碼
PICKUP_LEDGER_WARN_RATIO = 0.8
PICKUP_LEDGER_ENTRY_BYTES = 160  # 一筆最多占多少；剩下的空間比這少就算已滿
PICKUP_CHECK_INTERVAL_SECONDS = 30    # 多久檢查一次照片檔案有沒有被換掉
PICKUP_CHECK_BATCH_SECONDS = 20       # 一輪最多花多久計算照片內容，之後存檔並讓其他工作先進行
PICKUP_CHECK_PAUSE_SECONDS = 0.05     # 每算完一張停一下，不占滿磁碟
PICKUP_RECHECK_SECONDS = 5             # 有人取件時才核對的照片，同一張最快多久再讀一次
PICKUP_RECHECK_THREADS = 2            # 同時核對幾張；多的排隊，不占用其他工作的執行緒
PICKUP_EXPIRY_INTERVAL_SECONDS = 5    # 多久檢查一次有沒有到期的取件；有人先發現到期時立刻檢查
PICKUP_CLOCK_TOLERANCE_SECONDS = 60   # 主機時間和計時器推算的相差多少以內視為正常
PICKUP_CLOCK_SAVE_SECONDS = 60        # 還有沒到期的期限時，多久保存一次目前時間
PICKUP_SESSION_NAME_MAX = 60
PICKUP_GRACE_HOURS_MAX = 30 * 24      # 寬限期最長 30 天；結束時間最長一年後
PICKUP_MOVE_MAX = 500                 # 一次移動幾張照片的場次
PICKUP_STATUS_LIST_LIMIT = 50         # 後台一次列出幾張等待確認的照片
INTAKE_GATE_POLL_SECONDS = 0.1        # 收件與還原、重置互相等待時的檢查間隔（intake_gate.py）
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip()
if re.match(r"(?i)https?://[^/\s]", PUBLIC_BASE_URL):
    # 主機名稱不分大小寫，統一成小寫才能與瀏覽器送來的來源比對
    _base_url = urlsplit(PUBLIC_BASE_URL)
    PUBLIC_BASE_URL = _base_url._replace(scheme=_base_url.scheme.lower(), netloc=_base_url.netloc.lower()).geturl()
elif PUBLIC_BASE_URL:
    _env.warnings.append(f"PUBLIC_BASE_URL={PUBLIC_BASE_URL!r} 不是完整的網址（例如 https://photo.example.com），取件連結會打不開")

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

# 外網通道自動恢復（tunnels.py）：記住 admin 核准啟動過的通道，重開或意外中斷後自動啟動。
# 放在受保護資料夾（storage 以外）：備份帶不走，還原或搬移 storage 也不會讓別台主機自動對外開放
TUNNEL_STATE_FILE_NAME = "tunnel-state.json"
TUNNEL_STATE_LABEL = "外網通道的執行紀錄"
TUNNEL_STATE_LEGACY_FILE = STORAGE_DIR / "tunnel_state.json"  # 舊版的紀錄：沒有核准的依據，只用來提醒，不會據此啟動
# 上面的紀錄無法更新時，改在這裡註明哪一次授權已經結束（不在同一個資料夾，也不進備份）
# 檔名帶有受保護資料夾路徑的雜湊：兩份各自獨立的服務共用 LOG_DIR 時，不會刪掉或蓋掉對方的紀錄
_SECRETS_DIR_TAG = hashlib.sha256(os.path.normcase(MFA_SECRETS_DIR.resolve()).encode()).hexdigest()[:12]
TUNNEL_REVOKED_FILE = LOG_DIR / f"tunnel-revoked-{_SECRETS_DIR_TAG}.json"
TUNNEL_PROCESS_FILE = LOG_DIR / f"tunnel-process-{_SECRETS_DIR_TAG}.json"  # 同上：改記執行中的通道程序，服務當掉後才找得到並結束它
TUNNEL_PROBE_TIMEOUT_SECONDS = 3  # 自動恢復前確認本機服務有回應
TUNNEL_CHECK_INTERVAL_SECONDS = 5  # 多久檢查一次通道是否還在
# 第幾次重試前等幾秒；全部失敗後停止並在總覽警告（合計約 30 分鐘）
TUNNEL_RETRY_DELAYS_SECONDS = (5, 15, 30, 60, 120, 300, 300, 300, 300, 300)
TUNNEL_STABLE_SECONDS = 60  # 恢復後連續正常這麼久，才把重試次數歸零（避免一啟動就斷的通道無止盡重試）
# 活動模式：期限內異常結束也會自動恢復通道，其他時間是安全模式（event_mode.py）
TUNNEL_EVENT_DEFAULT_MINUTES = 8 * 60
TUNNEL_EVENT_MIN_MINUTES = 30
TUNNEL_EVENT_MAX_MINUTES = 24 * 60  # 每次授權的上限；延長是從按下的時候重新起算
TUNNEL_EVENT_CLOCK_TOLERANCE_SECONDS = 60  # 時鐘往回調不超過這麼多時，當成一般校時
TUNNEL_EVENT_REFRESH_SECONDS = 60  # 多久把「最後確認時間」寫進磁碟一次
TUNNEL_EVENT_WRITE_GRACE_SECONDS = 5 * 60  # 連續這麼久寫不進去就結束活動模式
TUNNEL_POLICY_NOTICE_FILE_NAME = "tunnel-policy-notice.json"  # 有這個檔案代表 admin 看過恢復政策的提醒
API_ADMIN_TUNNEL_EVENT_ROUTE = f"{API_ADMIN_PREFIX}/tunnel/event-mode"
API_ADMIN_TUNNEL_NOTICE_ROUTE = f"{API_ADMIN_PREFIX}/tunnel/policy-notice"
API_ADMIN_TUNNEL_EXCEPTION_ROUTE = f"{API_ADMIN_PREFIX}/tunnel/exception-start"
API_ADMIN_TUNNEL_LEFTOVER_ROUTE = f"{API_ADMIN_PREFIX}/tunnel/leftovers/dismiss"
CLOUDFLARE_READY_TIMEOUT_SECONDS = 2  # 向本機 cloudflared 查詢連線狀態的等待時間
API_ADMIN_TUNNEL_STATUS_ROUTE = f"{API_ADMIN_PREFIX}/tunnel/status"

INCOMING_PAGE_SIZE_DEFAULT = 24  # 後台照片列表每頁張數
INCOMING_PAGE_SIZE_MAX = 200
INCOMING_DELETE_MAX = 500           # 後台一次最多刪除幾張選取的照片
# 每個子帳號在這段時間內（滾動計算）合計最多刪除幾張，單張與批次一起算；admin 不受限制
STAFF_DELETE_LIMIT = 50
STAFF_DELETE_WINDOW_SECONDS = 10 * 60
# 子帳號停用取件（單張），和刪除照片分開計算
STAFF_REVOKE_LIMIT = 50
STAFF_REVOKE_WINDOW_SECONDS = 10 * 60
PICKUP_REVOKE_MAX = 500             # admin 一次最多停用幾張選取的照片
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
MIN_FREE_STORAGE_BYTES = _env.integer("MIN_FREE_STORAGE_BYTES", 100 * 1024 * 1024, 0)
# 剩餘空間低於此值時，後台總覽先提醒；低於 MIN_FREE_STORAGE_BYTES 才會暫停受理自拍
LOW_STORAGE_WARNING_BYTES = _env.integer("LOW_STORAGE_WARNING_BYTES", 2 * 1024 ** 3, 0)

# 安全設定
# 設 SECURE_COOKIES=true 可在 HTTPS 環境（如 ngrok）下強制 secure cookie
SECURE_COOKIES = _env.flag("SECURE_COOKIES")
PRODUCTION_MODE = _env.flag("PRODUCTION_MODE")
# SECURE_COOKIES 開啟時要求瀏覽器一年內都用 HTTPS 開啟本站。預設不影響同網域的其他子網域，
# 它們可能還在用 HTTP；確定全部都支援 HTTPS 時才設 HSTS_INCLUDE_SUBDOMAINS=true
HSTS_HEADER = "max-age=31536000" + ("; includeSubDomains" if _env.flag("HSTS_INCLUDE_SUBDOMAINS") else "")
ADMIN_ALLOWED_NETWORKS = _env.items("ADMIN_ALLOWED_NETWORKS", parse_network)
CSRF_COOKIE_NAME = "pb_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_TOKEN_BYTES = 32
CSRF_TRUSTED_ORIGINS = _env.items("CSRF_TRUSTED_ORIGINS", normalize_origin)

# 登入速率限制（IP 維度，防止分散式暴力破解）
LOGIN_RATE_LIMIT: int = _env.integer("LOGIN_RATE_LIMIT", 10, 1)   # 每個 IP 每分鐘最多 N 次
LOGIN_RATE_WINDOW: int = 60  # 秒

# 公開瀏覽速率限制（IP 維度）：取件查詢／照片、自拍頁版型各自計數，共用同一個上限。
# 活動現場的客人常共用 Wi-Fi（同一個對外 IP），一次取件約 4 個請求、開一次自拍頁約「1 + 版型數」個請求，
# 所以上限只用來擋異常大量請求；防止猜取件碼靠下方的 PICKUP_FAIL_*（只計錯誤次數）。
PUBLIC_RATE_LIMIT: int = _env.integer("PUBLIC_RATE_LIMIT", 300, 1)  # 每個 IP 每分鐘最多 N 次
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
PICKUP_NOT_FOUND_DETAIL = "找不到照片，可能是輸入錯誤、已過期或已停用，請洽主辦單位"  # 不說是哪一種
PICKUP_UNAVAILABLE_DETAIL = "目前暫時無法取件，請洽現場工作人員"  # 授權資料讀不到，和取件碼無關
# 取件碼「猜錯」鎖定：同一來源 IP（IPv6 以 /64 計）在時間內輸入錯誤達門檻，暫停該來源的所有取件查詢。
# 只算錯誤次數：正常客人輸入正確取件碼後載入縮圖、下載原圖都不會累計。
PICKUP_FAIL_LIMIT = _env.integer("PICKUP_FAIL_LIMIT", 30, 1)
PICKUP_FAIL_WINDOW_SECONDS = _env.integer("PICKUP_FAIL_WINDOW_SECONDS", 600, 1)
PICKUP_BLOCK_DURATION_SECONDS = _env.integer("PICKUP_BLOCK_DURATION_SECONDS", 900, 1)

# 敏感路徑及未匹配路由的掃描偵測；路徑以逗號分隔，結尾 * 表示字首。
SCAN_DETECT_WINDOW_SECONDS = _env.integer("SCAN_DETECT_WINDOW_SECONDS", 60, 1)
SCAN_BLOCK_THRESHOLD = _env.integer("SCAN_BLOCK_THRESHOLD", 5, 1)
# 不存在但也不可疑的網址（打錯字、舊連結）另外計數：客人常共用同一個 Wi-Fi IP，門檻要寬鬆得多
SCAN_NOT_FOUND_THRESHOLD = _env.integer("SCAN_NOT_FOUND_THRESHOLD", 30, 1)
SCAN_BLOCK_DURATION_SECONDS = _env.integer("SCAN_BLOCK_DURATION_SECONDS", 300, 1)
SCAN_SENSITIVE_PATHS = _env.items(
    "SCAN_SENSITIVE_PATHS", parse_scan_path,
    default="/.env,/.env.*,/.git,/wp-login.php,/wp-config.php,/actuator,"
            "/configprops,/manage/env,/debug,/api/debug,/_debug,/__debug__,"
            "/phpinfo.php,/php_info.php,/info.php,/test.php,/pi.php,/i.php,"
            "/server-status,/server-info,/graphql",
)
SCAN_NESTED_SENSITIVE_SUFFIXES = _env.items(
    "SCAN_NESTED_SENSITIVE_SUFFIXES", parse_scan_suffix, default="/.env,/.git/config,/.git/head",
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
# 可信任的反向代理 IP（逗號分隔；設定後才信任 X-Forwarded-For；空白＝不信任任何代理）
# 範例：TRUSTED_PROXY_IPS=127.0.0.1,::1
TRUSTED_PROXY_IPS: set = set()
for _proxy in filter(None, map(str.strip, os.getenv("TRUSTED_PROXY_IPS", "").split(","))):
    TRUSTED_PROXY_IPS.add(_proxy)
    try:
        parse_network(_proxy)
    except ValueError as _exc:
        _env.warnings.append(f"TRUSTED_PROXY_IPS 的{_exc}，這一項不會生效，經過該代理的客人會被當成同一個 IP")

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
SELFIE_RATE_LIMIT = _env.integer("SELFIE_RATE_LIMIT", 20, 1)  # 每個 IP 每分鐘最多合成 N 次
SELFIE_RATE_WINDOW = 60  # 秒

THUMB_MAX_CONCURRENCY = 2       # 同時生成縮圖的工作數（避免 CPU / 記憶體暴衝）
THUMB_UNFINISHED_MAX_AGE_SECONDS = 3600  # 寫到一半留下的縮圖暫存檔，超過多久才清除
THUMB_SIZE = 480                # 縮圖最長邊（px）
WS_SEND_TIMEOUT = 5.0           # WebSocket 單一連線送出逾時（秒），逾時視為死連線
GALLERY_PAGE_SIZE = 60           # /api/gallery 一次回傳幾張
GALLERY_PAGE_MAX = 200           # 呼叫端可指定的上限
GALLERY_LIST_TTL = 5.0          # /api/gallery 檔案列表記憶體快取秒數
PERF_SAMPLE_INTERVAL = 5.0      # 效能取樣間隔（秒）
PERF_HISTORY_SIZE = 120         # 保留取樣數（約 10 分鐘）
STATIC_CACHE_CONTROL = "public, max-age=3600"  # 字型靜態檔快取
BG_CACHE_CONTROL = "no-cache"   # 底圖：瀏覽器可快取，使用前以 ETag 確認（未變更回 304）
THUMB_CACHE_CONTROL = "private, max-age=86400"     # 後台與公開相簿的縮圖：只存在該瀏覽器，一天內不必重新驗證；取件縮圖不使用
TEMPLATE_CACHE_CONTROL = "private, max-age=3600"   # 模板預覽
INCOMING_CACHE_CONTROL = "private, no-cache"       # 原始照片：私人快取，使用前以 ETag 確認
PRIVATE_NO_STORE_PREFIXES = ("/api/admin", "/api/auth")  # 未自訂快取規則的回應一律 no-store
# 取件頁、取件原圖與縮圖（含錯誤與暫停查詢的回應）：網址帶取件碼，瀏覽器與中間代理都不保存，停用後才不會從快取看到。
PICKUP_NO_STORE_PREFIXES = ("/download", "/api/photo")
PICKUP_NO_STORE_HEADERS = {
    "Cache-Control": "private, no-store, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}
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
BACKUP_MEDIA_TYPE = "application/octet-stream"
# 備份建立中執行會改動 storage 的管理操作時：先回 409 警告，admin 帶此標頭確認後才執行，操作成功後停止備份
BACKUP_CANCEL_CONFIRM_HEADER = "X-Backup-Cancel-Confirm"
# 不影響備份內容、建立中仍可直接執行的管理端狀態變更（字首比對）
BACKUP_GUARD_EXEMPT_PREFIXES = (
    f"{API_ADMIN_PREFIX}/step-up",  # 不改動資料；接著執行的操作會再檢查一次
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

# 取件授權的狀態與管理員確認
API_ADMIN_PICKUP_ROUTE = f"{API_ADMIN_PREFIX}/pickup"

# 後台上傳還原
API_ADMIN_RESTORE_ROUTE = f"{API_ADMIN_PREFIX}/restore"
API_ADMIN_RESTORE_UPLOAD_ROUTE = f"{API_ADMIN_RESTORE_ROUTE}/upload"
API_ADMIN_RESTORE_STATUS_ROUTE = f"{API_ADMIN_RESTORE_ROUTE}/status"
BACKUP_RESTORE_MAX_UPLOAD_BYTES = _env.integer("BACKUP_RESTORE_MAX_UPLOAD_BYTES", 50 * 1024 ** 3, 1)
# 從開始上傳備份檔起算，必須在此時限內上傳完備份檔並送出金鑰檔，逾時即刪除上傳檔
BACKUP_RESTORE_WINDOW_SECONDS = _env.integer("BACKUP_RESTORE_WINDOW_SECONDS", 60 * 60, 1)
BACKUP_RESTORE_UPLOAD_TTL_SECONDS = 30 * 60      # 驗證完成後等待確認的時限
BACKUP_RESTORE_DRAIN_SECONDS = 15                # 維護模式等待進行中請求結束的上限；超過就取消還原
BACKUP_RESTORE_RETRY_AFTER_SECONDS = 60
BACKUP_RESTORE_FILENAME_HEADER = "X-Backup-Filename"
BACKUP_UPLOAD_WRITE_CHUNK_BYTES = 4 * 1024 * 1024

# 後台「系統參數」：可在管理頁即時調整的設定（僅 admin）。
# 優先序：有設定對應環境變數時以環境變數為準，後台顯示為唯讀；否則使用 SYSTEM_SETTINGS_FILE，最後才是預設值。
# 上下限只約束後台輸入（環境變數沿用上方既有檢查）；ui_scale 是後台顯示單位換算（例如位元組 → MB）。
SYSTEM_SETTINGS_FILE = STORAGE_DIR / "system_settings.json"
API_ADMIN_SYSTEM_SETTINGS_ROUTE = f"{API_ADMIN_PREFIX}/system-settings"
API_ADMIN_LOGS_ROUTE = f"{API_ADMIN_PREFIX}/logs"
API_ADMIN_LOGS_DOWNLOAD_ROUTE = f"{API_ADMIN_PREFIX}/logs/download"
# guard：儲存時的再次驗證（見 runtime_settings）。label、unit 與後台畫面相同，錯誤訊息用它們說明是哪一欄（tests 會比對畫面文字）
SYSTEM_SETTING_SPECS = (
    {"key": "login_rate_limit", "guard": "protection", "label": "登入速率限制", "unit": "次／分鐘", "env": "LOGIN_RATE_LIMIT", "kind": "int",
     "default": LOGIN_RATE_LIMIT, "min": 5, "max": 100, "ui_scale": 1},
    {"key": "selfie_rate_limit", "guard": "protection", "label": "自拍合成速率限制", "unit": "次／分鐘", "env": "SELFIE_RATE_LIMIT", "kind": "int",
     "default": SELFIE_RATE_LIMIT, "min": 1, "max": 120, "ui_scale": 1},
    {"key": "public_rate_limit", "guard": "protection", "label": "取件與自拍頁瀏覽上限", "unit": "次／分鐘", "env": "PUBLIC_RATE_LIMIT", "kind": "int",
     "default": PUBLIC_RATE_LIMIT, "min": 30, "max": 5000, "ui_scale": 1},
    {"key": "pickup_fail_limit", "guard": "protection", "label": "取件碼錯誤上限", "unit": "次", "env": "PICKUP_FAIL_LIMIT", "kind": "int",
     "default": PICKUP_FAIL_LIMIT, "min": 3, "max": 100, "ui_scale": 1},
    {"key": "pickup_fail_window_seconds", "guard": "protection", "label": "取件碼錯誤計算時間", "unit": "分鐘", "env": "PICKUP_FAIL_WINDOW_SECONDS", "kind": "int",
     "default": PICKUP_FAIL_WINDOW_SECONDS, "min": 60, "max": 24 * 60 * 60, "ui_scale": 60},
    {"key": "pickup_block_duration_seconds", "guard": "protection", "label": "取件暫停時間", "unit": "分鐘", "env": "PICKUP_BLOCK_DURATION_SECONDS", "kind": "int",
     "default": PICKUP_BLOCK_DURATION_SECONDS, "min": 60, "max": 24 * 60 * 60, "ui_scale": 60},
    {"key": "scan_detect_window_seconds", "guard": "protection", "label": "掃描偵測時間", "unit": "秒", "env": "SCAN_DETECT_WINDOW_SECONDS", "kind": "int",
     "default": SCAN_DETECT_WINDOW_SECONDS, "min": 10, "max": 3600, "ui_scale": 1},
    {"key": "scan_block_threshold", "guard": "protection", "label": "掃描封鎖門檻", "unit": "次", "env": "SCAN_BLOCK_THRESHOLD", "kind": "int",
     "default": SCAN_BLOCK_THRESHOLD, "min": 2, "max": 100, "ui_scale": 1},
    {"key": "scan_not_found_threshold", "guard": "protection", "label": "不存在網址的上限", "unit": "次", "env": "SCAN_NOT_FOUND_THRESHOLD", "kind": "int",
     "default": SCAN_NOT_FOUND_THRESHOLD, "min": 5, "max": 1000, "ui_scale": 1},
    {"key": "scan_block_duration_seconds", "guard": "protection", "label": "掃描封鎖時間", "unit": "秒", "env": "SCAN_BLOCK_DURATION_SECONDS", "kind": "int",
     "default": SCAN_BLOCK_DURATION_SECONDS, "min": 30, "max": 24 * 60 * 60, "ui_scale": 1},
    {"key": "min_free_storage_bytes", "guard": "operations", "label": "暫停自拍的剩餘空間", "unit": "MB", "env": "MIN_FREE_STORAGE_BYTES", "kind": "int",
     "default": MIN_FREE_STORAGE_BYTES, "min": 0, "max": 1024 ** 4, "ui_scale": 1024 * 1024},
    {"key": "low_storage_warning_bytes", "guard": "operations", "label": "磁碟空間提醒值", "unit": "MB", "env": "LOW_STORAGE_WARNING_BYTES", "kind": "int",
     "default": LOW_STORAGE_WARNING_BYTES, "min": 0, "max": 1024 ** 4, "ui_scale": 1024 * 1024},
    {"key": "backup_restore_window_seconds", "guard": "operations", "label": "還原上傳時限", "unit": "分鐘", "env": "BACKUP_RESTORE_WINDOW_SECONDS", "kind": "int",
     "default": BACKUP_RESTORE_WINDOW_SECONDS, "min": 5 * 60, "max": 24 * 60 * 60, "ui_scale": 60},
    {"key": "log_level", "guard": "operations", "label": "日誌等級", "env": "LOG_LEVEL", "kind": "choice",
     "default": LOG_LEVEL, "choices": LOG_LEVEL_CHOICES},
    # 清單型設定；access 會影響誰能進入後台或讀取 API
    {"key": "admin_allowed_networks", "guard": "access", "label": "管理員 IP 白名單", "env": "ADMIN_ALLOWED_NETWORKS", "kind": "list", "item": "network",
     "default": tuple(str(network) for network in ADMIN_ALLOWED_NETWORKS), "max_items": 64},
    {"key": "csrf_trusted_origins", "guard": "access", "label": "額外信任的後台網址", "env": "CSRF_TRUSTED_ORIGINS", "kind": "list", "item": "origin",
     "default": CSRF_TRUSTED_ORIGINS, "max_items": 32},
    {"key": "cors_origins", "guard": "access", "label": "允許跨來源讀取的網址（CORS）", "env": "CORS_ORIGINS", "kind": "list", "item": "origin",
     "default": tuple(CORS_ORIGINS), "max_items": 32},
    {"key": "scan_sensitive_paths", "guard": "protection", "label": "敏感路徑", "env": "SCAN_SENSITIVE_PATHS", "kind": "list", "item": "scan_path",
     "default": SCAN_SENSITIVE_PATHS, "max_items": 200},
    {"key": "scan_nested_sensitive_suffixes", "guard": "protection", "label": "巢狀敏感路徑結尾", "env": "SCAN_NESTED_SENSITIVE_SUFFIXES", "kind": "list",
     "item": "scan_suffix", "default": SCAN_NESTED_SENSITIVE_SUFFIXES, "max_items": 50},
)
SETTINGS_RECORD_FILE_NAME = "verified-settings.json"  # 上次確認過的系統參數，放在 MFA_SECRETS_DIR（見 settings_record.py）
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
AUDIT_LOG_MAX_BYTES = _env.integer("AUDIT_LOG_MAX_BYTES", 2 * 1024 * 1024, 64 * 1024)
AUDIT_LOG_BACKUP_COUNT = _env.integer("AUDIT_LOG_BACKUP_COUNT", 9, 1, 50)
API_ADMIN_AUDIT_ROUTE = f"{API_ADMIN_PREFIX}/audit-log"
API_ADMIN_AUDIT_DOWNLOAD_ROUTE = f"{API_ADMIN_PREFIX}/audit-log/download"
# 未登入者被擋下的登入（403／429）：同一來源在這段時間內只記第一筆，避免灌滿操作紀錄
AUDIT_BLOCKED_LOGIN_INTERVAL_SECONDS = 60.0
AUDIT_VIEW_DEFAULT_LIMIT = 100
AUDIT_VIEW_MAX_LIMIT = 500
AUDIT_VIEW_QUERY_MAX_LENGTH = 100
AUDIT_LOGIN_ROUTES = frozenset({
    f"{API_AUTH_PREFIX}/login", f"{API_AUTH_PREFIX}/mfa/verify", f"{API_AUTH_PREFIX}/mfa/setup-code",
    f"{API_AUTH_PREFIX}/mfa/setup/confirm",
})
# 紀錄範圍：/api/admin 與 /api/auth 底下會改變狀態的請求，加上下列會帶走資料的 GET
AUDIT_PATH_PREFIXES = (API_ADMIN_PREFIX + "/", API_AUTH_PREFIX + "/")
AUDIT_GET_ROUTES = frozenset({
    f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download",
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
# 操作名稱：(方法, 路由樣板) → (中文名稱, 英文名稱)；未列出的路由以「方法 路徑」顯示（tests 會檢查每條後台路由都有名稱）
AUDIT_ACTION_LABELS = {
    ("POST", f"{API_AUTH_PREFIX}/login"): ("登入", "Sign in"),
    ("POST", f"{API_AUTH_PREFIX}/logout"): ("登出", "Sign out"),
    ("POST", f"{API_AUTH_PREFIX}/mfa/verify"): ("登入（第二步）", "Sign in (step 2)"),
    ("POST", f"{API_AUTH_PREFIX}/mfa/cancel"): ("取消登入", "Cancel sign-in"),
    ("POST", f"{API_AUTH_PREFIX}/mfa/setup-code"): ("輸入設定授權碼", "Enter setup code"),
    ("POST", f"{API_AUTH_PREFIX}/mfa/setup"): ("取得兩步驟驗證設定", "Load two-step setup"),
    ("POST", f"{API_AUTH_PREFIX}/mfa/setup/confirm"): ("首次設定兩步驟驗證", "Set up two-step verification"),
    ("POST", f"{API_ADMIN_PREFIX}/mfa/enroll"): ("開始設定驗證器", "Start authenticator setup"),
    ("POST", f"{API_ADMIN_PREFIX}/mfa/enroll/confirm"): ("開啟或更換驗證器", "Turn on or replace authenticator"),
    ("POST", f"{API_ADMIN_PREFIX}/mfa/recovery-codes"): ("重新產生復原碼", "Regenerate recovery codes"),
    ("POST", f"{API_ADMIN_PREFIX}/mfa/disable"): ("關閉兩步驟驗證", "Turn off two-step verification"),
    ("POST", f"{API_ADMIN_PREFIX}/mfa/reset"): ("重設兩步驟驗證", "Reset two-step verification"),
    ("POST", f"{API_ADMIN_PREFIX}/step-up"): ("再次驗證", "Verify again"),
    ("POST", f"{API_ADMIN_PREFIX}/accounts"): ("新增帳號", "Add account"),
    ("PUT", f"{API_ADMIN_PREFIX}/accounts/password"): ("修改密碼", "Change password"),
    ("DELETE", f"{API_ADMIN_PREFIX}/accounts"): ("刪除帳號", "Delete account"),
    ("POST", ADMIN_FAVICON_ROUTE): ("上傳網站圖示", "Upload site icon"),
    ("DELETE", ADMIN_FAVICON_ROUTE): ("移除網站圖示", "Remove site icon"),
    ("POST", f"{API_ADMIN_PREFIX}/upload-bg"): ("上傳首頁底圖", "Upload homepage background"),
    ("DELETE", f"{API_ADMIN_PREFIX}/bg"): ("移除首頁底圖", "Remove homepage background"),
    ("POST", f"{API_ADMIN_PREFIX}/index-text"): ("修改首頁文字", "Edit homepage text"),
    ("POST", API_ADMIN_BACKUP_ROUTE): ("建立加密備份", "Create encrypted backup"),
    ("DELETE", f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}"): ("取消或刪除備份", "Cancel or delete backup"),
    ("GET", f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download"): ("下載備份檔", "Download backup file"),
    ("POST", f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/download"): ("下載備份前的再次驗證", "Verify before backup download"),
    ("POST", f"{API_ADMIN_BACKUP_ROUTE}/{{job_id}}/key"): ("下載備份金鑰檔", "Download backup key file"),
    ("POST", API_ADMIN_RESTORE_UPLOAD_ROUTE): ("上傳待還原備份", "Upload backup to restore"),
    ("POST", f"{API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/key"): ("提供還原金鑰", "Provide restore key"),
    ("DELETE", API_ADMIN_RESTORE_UPLOAD_ROUTE): ("取消待還原備份", "Cancel pending restore"),
    ("POST", f"{API_ADMIN_RESTORE_ROUTE}/{{pending_id}}/confirm"): ("確認還原備份", "Confirm restore"),
    ("POST", f"{API_ADMIN_RESTORE_ROUTE}/previous/{{name}}/delete"): ("刪除還原前資料", "Delete pre-restore data"),
    ("POST", f"{API_ADMIN_PREFIX}/gallery-settings"): ("修改公開相簿設定", "Edit public gallery settings"),
    ("POST", f"{API_ADMIN_PREFIX}/announcement-settings"): ("修改系統公告", "Edit announcement"),
    ("POST", f"{API_ADMIN_PREFIX}/fonts"): ("上傳字型", "Upload fonts"),
    ("DELETE", f"{API_ADMIN_PREFIX}/fonts/{{filename}}"): ("刪除字型", "Delete font"),
    ("DELETE", f"{API_ADMIN_PREFIX}/incoming/{{filename}}"): ("刪除照片", "Delete photo"),
    ("POST", f"{API_ADMIN_PREFIX}/incoming/delete"): ("刪除選取的照片", "Delete selected photos"),
    ("DELETE", f"{API_ADMIN_PREFIX}/incoming"): ("清空所有照片", "Delete all photos"),
    ("PUT", f"{API_ADMIN_PREFIX}/incoming/{{filename}}/gallery"): ("切換公開相簿顯示", "Change photo visibility in gallery"),
    ("POST", f"{API_ADMIN_PREFIX}/upload-incoming"): ("上傳照片", "Upload photo"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/revoke"): ("停用一張照片的取件", "Disable pickup for one photo"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/revoke-selected"): ("批次停用選取照片的取件", "Disable pickup for selected photos"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/reissue"): ("補發取件碼", "Issue a new pickup code"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/open"): ("開放暫停中的取件", "Reopen paused pickups"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/sessions"): ("建立限時場次", "Create a timed session"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/sessions/change"): ("改變場次期限", "Change a session's deadline"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/sessions/revoke"): ("整場停用取件", "Disable pickup for a whole session"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/move"): ("移動照片的場次", "Move photos to another session"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/limit"): ("指定單張取件期限", "Set one photo's pickup deadline"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/clock"): ("確認主機時間", "Confirm the host clock"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/upgrade"): ("確認第一次升級的既有照片", "Confirm existing photos after the first upgrade"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/intake"): ("把收件方式改為不限期限", "Switch new photos to unlimited pickup"),
    ("POST", f"{API_ADMIN_PICKUP_ROUTE}/replacement"): ("確認被換掉的照片", "Confirm a replaced photo"),
    ("POST", f"{API_ADMIN_STATS_ROUTE}/reset"): ("活動統計歸零", "Reset event statistics"),
    ("POST", f"{API_ADMIN_PREFIX}/open-incoming-folder"): ("開啟照片資料夾", "Open photo folder"),
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/domain"): ("修改 ngrok 網域", "Edit ngrok domain"),
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/token"): ("修改 ngrok Token", "Edit ngrok token"),
    ("PUT", f"{API_ADMIN_PREFIX}/ngrok/traffic-policy"): ("修改 ngrok 防護規則", "Edit ngrok traffic policy"),
    ("DELETE", f"{API_ADMIN_PREFIX}/ngrok/config"): ("清除 ngrok 憑證", "Clear ngrok credentials"),
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/start"): ("啟動 ngrok", "Start ngrok"),
    ("POST", f"{API_ADMIN_PREFIX}/ngrok/stop"): ("停止 ngrok", "Stop ngrok"),
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/config"): ("修改 Cloudflare Tunnel 設定", "Edit Cloudflare Tunnel settings"),
    ("DELETE", f"{API_ADMIN_PREFIX}/cloudflare/config"): ("清除 Cloudflare Tunnel 憑證", "Clear Cloudflare Tunnel credentials"),
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/install"): ("下載 cloudflared", "Download cloudflared"),
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/start"): ("啟動 Cloudflare Tunnel", "Start Cloudflare Tunnel"),
    ("POST", f"{API_ADMIN_PREFIX}/cloudflare/stop"): ("停止 Cloudflare Tunnel", "Stop Cloudflare Tunnel"),
    # 不是網頁請求：背景工作自動執行，操作者記為系統
    ("AUTO", "tunnel/recover"): ("自動恢復對外通道", "Restart tunnel automatically"),
    ("AUTO", "tunnel/blocked"): ("沒有自動恢復對外通道", "Tunnel not restarted automatically"),
    ("AUTO", "tunnel/approval"): ("對外通道的啟動授權失效", "Tunnel approval ended"),
    ("AUTO", "tunnel/leftover"): ("結束上次留下的通道程序", "Stop leftover tunnel process"),
    ("AUTO", "tunnel/event-mode"): ("活動模式結束", "Event mode ended"),
    ("POST", API_ADMIN_TUNNEL_EVENT_ROUTE): ("開啟或延長活動模式", "Turn on or extend event mode"),
    ("DELETE", API_ADMIN_TUNNEL_EVENT_ROUTE): ("提早結束活動模式", "End event mode early"),
    ("POST", API_ADMIN_TUNNEL_EXCEPTION_ROUTE): ("例外啟動對外通道（舊程序未確認結束）", "Start tunnel by exception (old process not confirmed)"),
    ("POST", API_ADMIN_TUNNEL_LEFTOVER_ROUTE): ("解除舊通道程序的警告", "Clear old tunnel process warning"),
    ("POST", API_ADMIN_TUNNEL_NOTICE_ROUTE): ("確認通道恢復政策的提醒", "Acknowledge tunnel policy notice"),
    ("POST", f"{API_ADMIN_PREFIX}/line/config"): ("修改 LINE 設定", "Edit LINE settings"),
    ("DELETE", f"{API_ADMIN_PREFIX}/line/config"): ("清除 LINE 憑證", "Clear LINE credentials"),
    ("POST", f"{API_ADMIN_PREFIX}/line/verify"): ("重新測試 LINE 憑證", "Retest LINE credentials"),
    ("POST", f"{API_ADMIN_PREFIX}/selfie-settings"): ("修改自拍活動設定", "Edit selfie event settings"),
    ("POST", f"{API_ADMIN_PREFIX}/templates"): ("上傳模板", "Upload template"),
    ("POST", f"{API_ADMIN_PREFIX}/templates/{{template_id}}/slots"): ("修改模板槽位", "Edit template slots"),
    ("PUT", f"{API_ADMIN_PREFIX}/templates/{{template_id}}"): ("編輯模板", "Edit template"),
    ("PUT", f"{API_ADMIN_PREFIX}/templates/order"): ("調整模板順序", "Reorder templates"),
    ("POST", f"{API_ADMIN_PREFIX}/templates/replace-image"): ("更換模板底圖", "Replace template image"),
    ("DELETE", f"{API_ADMIN_PREFIX}/templates/{{template_id}}"): ("刪除模板", "Delete template"),
    ("PUT", API_ADMIN_SYSTEM_SETTINGS_ROUTE): ("修改系統參數", "Edit system settings"),
    ("GET", API_ADMIN_LOGS_DOWNLOAD_ROUTE): ("下載系統日誌", "Download system log"),
    ("GET", API_ADMIN_AUDIT_DOWNLOAD_ROUTE): ("下載操作紀錄", "Download audit log"),
    ("POST", f"{API_ADMIN_PREFIX}/reset"): ("系統重置", "Reset system"),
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

if MIN_FREE_STORAGE_BYTES > LOW_STORAGE_WARNING_BYTES:
    _env.warnings.append("LOW_STORAGE_WARNING_BYTES 小於 MIN_FREE_STORAGE_BYTES：自拍已經暫停時，總覽才會提醒空間不足")
_env.finish()
ENVIRONMENT_WARNINGS = tuple(_env.warnings)  # 啟動時寫進日誌


def create_storage_dirs() -> None:
    """由取得 storage 使用權的程序呼叫。不可在載入模組時建立：指令列還原替換資料夾的途中，會擋住新的 storage 就位。"""
    for directory in (INCOMING_DIR, BG_DIR, THUMB_DIR, FONTS_DIR, TEMPLATES_DIR):
        directory.mkdir(parents=True, exist_ok=True)
