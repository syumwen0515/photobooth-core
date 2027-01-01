"""所有路由的安全分類，以及執行功能前的統一檢查。

- 每個「方法 + 路由」都要登記在 ROUTES，並寫明由哪一個函式處理。沒有登記、換成別的函式、
  應該再次驗證卻沒有接上 step_up 的路由，一律拒絕。不從網址猜測敏感程度，公開功能也要登記。
- 檢查放在比對路由之後：判斷依據是實際會執行的路由，不是請求自稱的內容。
- 標示「每次」的路由只接上 step_up 不算驗證過：請求沒有真的通過再次驗證時，成功的回應不會送出，也沒有能用來寫入的 permit。
- 路由裡原有的登入與權限檢查仍然保留，這裡是第二層。

新增路由時在 ROUTES 加一行；docs/admin-api.md 的清單由 python -m app.route_security 產生。
"""

import logging
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection
from starlette.routing import BaseRoute, Match, Mount, WebSocketRoute

from app import auth, config, request_security, step_up

logger = logging.getLogger(__name__)

# 誰可以使用
PUBLIC = "public"        # 客人與外部服務
PRE_LOGIN = "pre_login"  # 登入頁與登入途中；不需要登入，仍檢查來源與 CSRF
SESSION = "session"      # 任何已登入的帳號
ADMIN = "admin"          # 只有 admin

# 再次驗證
NONE = ""
EVERY = "every"    # 每次都要密碼與新的驗證碼
SCOPED = "scoped"  # 同一範圍 10 分鐘內免重複
FIELDS = "fields"  # 依送出的欄位採用最嚴格的分類
DEPENDS = "depends"  # 依操作當下的實際狀態；什麼情況要驗證寫在 when，由路由判斷並在寫入時再確認
TICKET = "ticket"  # 要有前一步取得的短效憑證


class Rule(NamedTuple):
    access: str
    handler: str  # app.routes 底下的「模組.函式」；靜態目錄是掛載時的名稱
    name: str
    check: str = NONE
    scope: str = ""
    when: str = ""
    # 登入由路由自己檢查：頁面要轉到登入頁，WebSocket 要以關閉代碼說明原因
    own_login_check: bool = False


WEBSOCKET, MOUNT = "WEBSOCKET", "MOUNT"
_ADMIN, _AUTH, _CUSTOMER = config.API_ADMIN_PREFIX, config.API_AUTH_PREFIX, config.API_CUSTOMER_PREFIX
_BACKUP, _RESTORE, _PICKUP = config.API_ADMIN_BACKUP_ROUTE, config.API_ADMIN_RESTORE_ROUTE, config.API_ADMIN_PICKUP_ROUTE
_ACCOUNTS, _CONNECTIONS = step_up.ACCOUNTS, step_up.CONNECTIONS

ROUTES: Dict[Tuple[str, str], Rule] = {
    # ── 公開 ──
    ("GET", "/"): Rule(PUBLIC, "pages.get_index", "首頁"),
    ("GET", config.SELFIE_PAGE_ROUTE): Rule(PUBLIC, "pages.get_selfie_page", "手機自拍頁"),
    ("GET", config.ROBOTS_TXT_ROUTE): Rule(PUBLIC, "pages.get_robots_txt", "爬蟲規則"),
    ("GET", config.FAVICON_ROUTE): Rule(PUBLIC, "pages.get_favicon", "網站圖示"),
    ("GET", config.APPLE_TOUCH_ICON_ROUTES[0]): Rule(PUBLIC, "pages.get_apple_touch_icon", "iPhone 主畫面圖示"),
    ("GET", config.APPLE_TOUCH_ICON_ROUTES[1]): Rule(PUBLIC, "pages.get_apple_touch_icon", "iPhone 主畫面圖示（指定尺寸）"),
    ("GET", "/api"): Rule(PUBLIC, "system.read_root", "服務名稱"),
    ("GET", config.HEALTH_LIVE_ROUTE): Rule(PUBLIC, "system.health_live", "監控：程序是否活著"),
    ("GET", "/health/ready"): Rule(PUBLIC, "system.health_ready", "監控：服務是否正常"),
    ("GET", "/api/ngrok-url"): Rule(PUBLIC, "system.get_ngrok_url_public", "目前的公開網址"),
    ("GET", "/api/index-text"): Rule(PUBLIC, "site.get_index_text", "首頁文字"),
    ("GET", "/api/announcement"): Rule(PUBLIC, "site.get_announcement", "系統公告"),
    ("GET", "/api/fonts"): Rule(PUBLIC, "site.list_fonts_public", "字型清單"),
    ("GET", "/api/gallery"): Rule(PUBLIC, "gallery.get_gallery_list", "公開相簿"),
    ("GET", "/api/gallery/thumb/{filename}"): Rule(PUBLIC, "gallery.get_gallery_thumb_public", "公開相簿縮圖"),
    ("GET", config.PICKUP_PAGE_ROUTE): Rule(PUBLIC, "pickup.get_pickup_page", "取件頁"),
    ("POST", config.API_PICKUP_ROUTE): Rule(PUBLIC, "pickup.lookup_pickup_code", "查詢取件碼"),
    ("GET", "/download/{code}"): Rule(PUBLIC, "pickup.photo_download_page", "照片下載頁"),
    ("GET", "/api/photo/{code}"): Rule(PUBLIC, "pickup.serve_photo", "以取件碼下載照片"),
    ("POST", "/api/photo/{code}/picked"): Rule(PUBLIC, "pickup.mark_photo_picked", "記錄已取件"),
    ("GET", "/api/photo/{code}/thumb"): Rule(PUBLIC, "pickup.serve_photo_thumb", "以取件碼取得縮圖"),
    ("GET", f"{_CUSTOMER}/templates"): Rule(PUBLIC, "selfie.customer_list_templates", "自拍模板清單"),
    ("GET", f"{_CUSTOMER}/templates/{{template_id}}/image"): Rule(PUBLIC, "selfie.customer_template_image", "自拍模板圖片"),
    ("POST", f"{_CUSTOMER}/composite"): Rule(PUBLIC, "selfie.customer_composite", "自拍合成"),
    ("POST", "/api/line/webhook"): Rule(PUBLIC, "line.line_webhook", "LINE 訊息（驗證 LINE 簽章）"),
    (MOUNT, config.STATIC_BG_ROUTE): Rule(PUBLIC, "bg", "首頁底圖"),
    (MOUNT, config.STATIC_FONTS_ROUTE): Rule(PUBLIC, "fonts", "字型檔"),

    # ── 登入前 ──
    ("GET", "/login"): Rule(PRE_LOGIN, "pages.get_login_page", "登入頁"),
    ("GET", f"{_AUTH}/csrf"): Rule(PRE_LOGIN, "accounts.csrf_token", "取得 CSRF 憑證"),
    ("GET", f"{_AUTH}/me"): Rule(PRE_LOGIN, "accounts.get_me", "查詢目前登入"),
    ("POST", f"{_AUTH}/login"): Rule(PRE_LOGIN, "accounts.login", "登入"),
    ("POST", f"{_AUTH}/logout"): Rule(PRE_LOGIN, "accounts.logout", "登出"),
    ("GET", f"{_AUTH}/mfa/stage"): Rule(PRE_LOGIN, "mfa.get_login_stage", "查詢登入進行到哪一步"),
    ("POST", f"{_AUTH}/mfa/cancel"): Rule(PRE_LOGIN, "mfa.cancel_login", "取消登入"),
    ("POST", f"{_AUTH}/mfa/verify"): Rule(PRE_LOGIN, "mfa.verify_login", "登入第二步", TICKET),
    ("POST", f"{_AUTH}/mfa/setup-code"): Rule(PRE_LOGIN, "mfa.verify_setup_code", "輸入設定授權碼", TICKET),
    ("POST", f"{_AUTH}/mfa/setup"): Rule(PRE_LOGIN, "mfa.load_login_setup", "首次設定：取得 QR Code", TICKET),
    ("POST", f"{_AUTH}/mfa/setup/confirm"): Rule(PRE_LOGIN, "mfa.confirm_login_setup", "首次設定：確認驗證碼", TICKET),

    # ── 帳號與兩步驟驗證 ──
    ("GET", "/admin"): Rule(SESSION, "pages.get_admin_page", "後台頁面", own_login_check=True),
    (WEBSOCKET, config.WS_PHOTO_ROUTE): Rule(SESSION, "live.websocket_endpoint", "後台即時更新", own_login_check=True),
    ("GET", f"{_ADMIN}/accounts"): Rule(SESSION, "accounts.list_accounts", "檢視帳號列表"),
    ("POST", f"{_ADMIN}/accounts"): Rule(ADMIN, "accounts.add_account", "新增帳號", SCOPED, _ACCOUNTS),
    ("DELETE", f"{_ADMIN}/accounts"): Rule(ADMIN, "accounts.delete_account", "刪除帳號", SCOPED, _ACCOUNTS),
    ("PUT", f"{_ADMIN}/accounts/password"): Rule(SESSION, "accounts.change_password", "修改密碼", EVERY),
    ("POST", f"{_ADMIN}/step-up"): Rule(ADMIN, "mfa.verify_step_up", "再次驗證", EVERY),
    ("GET", f"{_ADMIN}/mfa"): Rule(SESSION, "mfa.get_mfa_status", "檢視自己的兩步驟驗證"),
    ("POST", f"{_ADMIN}/mfa/enroll"): Rule(SESSION, "mfa.start_enrollment", "開啟或更換驗證器", EVERY),
    ("POST", f"{_ADMIN}/mfa/enroll/confirm"): Rule(SESSION, "mfa.confirm_enrollment", "確認新的驗證器", TICKET),
    ("POST", f"{_ADMIN}/mfa/recovery-codes"): Rule(SESSION, "mfa.regenerate_recovery_codes", "重新產生復原碼", EVERY),
    ("POST", f"{_ADMIN}/mfa/disable"): Rule(SESSION, "mfa.disable_mfa", "關閉自己的兩步驟驗證", EVERY),
    ("POST", f"{_ADMIN}/mfa/reset"): Rule(ADMIN, "mfa.reset_mfa", "重設兩步驟驗證", EVERY),

    # ── 備份、還原與重置 ──
    ("GET", f"{_BACKUP}/status"): Rule(ADMIN, "backups.get_backup_status", "檢視備份狀態"),
    ("POST", _BACKUP): Rule(ADMIN, "backups.create_admin_backup", "建立備份", EVERY),
    ("GET", f"{_BACKUP}/{{job_id}}"): Rule(ADMIN, "backups.get_admin_backup_job", "查詢備份進度"),
    ("DELETE", f"{_BACKUP}/{{job_id}}"): Rule(
        ADMIN, "backups.cancel_admin_backup", "取消或刪除備份", DEPENDS, when="刪除已建立的備份：每次；取消建立中的：不需要"),
    ("POST", f"{_BACKUP}/{{job_id}}/download"): Rule(
        ADMIN, "backups.authorize_admin_backup_download", "授權下載備份一次", EVERY),
    ("GET", f"{_BACKUP}/{{job_id}}/download"): Rule(ADMIN, "backups.download_admin_backup", "下載備份", TICKET),
    ("POST", f"{_BACKUP}/{{job_id}}/key"): Rule(ADMIN, "backups.download_admin_backup_key", "匯出備份解密金鑰", EVERY),
    ("GET", config.API_ADMIN_RESTORE_STATUS_ROUTE): Rule(ADMIN, "backups.get_restore_status", "檢視還原狀態"),
    ("POST", config.API_ADMIN_RESTORE_UPLOAD_ROUTE): Rule(ADMIN, "backups.upload_restore_backup", "上傳待還原的備份"),
    ("DELETE", config.API_ADMIN_RESTORE_UPLOAD_ROUTE): Rule(ADMIN, "backups.cancel_restore_upload", "取消待還原的備份"),
    ("POST", f"{_RESTORE}/{{pending_id}}/key"): Rule(ADMIN, "backups.verify_restore_with_key", "提供還原金鑰"),
    ("POST", f"{_RESTORE}/{{pending_id}}/confirm"): Rule(ADMIN, "backups.confirm_restore", "還原備份", EVERY),
    ("GET", f"{_RESTORE}/previous"): Rule(ADMIN, "backups.list_previous_storage", "檢視還原前資料"),
    ("POST", f"{_RESTORE}/previous/{{name}}/delete"): Rule(ADMIN, "backups.delete_previous_storage", "刪除還原前資料", EVERY),
    ("POST", f"{_ADMIN}/reset"): Rule(ADMIN, "reset.reset_system", "重置系統", EVERY),

    # ── 照片 ──
    (MOUNT, config.STATIC_INCOMING_ROUTE): Rule(SESSION, "incoming_photos", "檢視原始照片"),
    ("GET", f"{_ADMIN}/incoming"): Rule(SESSION, "incoming.list_incoming", "檢視照片列表"),
    ("GET", f"{_ADMIN}/incoming/thumb/{{filename}}"): Rule(SESSION, "incoming.get_incoming_thumb", "檢視照片縮圖"),
    ("GET", f"{_ADMIN}/incoming/{{filename}}/info"): Rule(SESSION, "incoming.get_photo_info", "檢視照片資訊"),
    ("PUT", f"{_ADMIN}/incoming/{{filename}}/gallery"): Rule(
        SESSION, "incoming.set_photo_gallery_visibility", "切換照片是否出現在公開相簿"),
    ("DELETE", f"{_ADMIN}/incoming/{{filename}}"): Rule(SESSION, "incoming.delete_incoming", "刪除一張照片"),
    ("POST", f"{_ADMIN}/incoming/delete"): Rule(SESSION, "incoming.delete_selected_incoming", "批次刪除選取的照片", EVERY),
    ("DELETE", f"{_ADMIN}/incoming"): Rule(ADMIN, "incoming.clear_incoming", "清空所有照片", EVERY),
    ("POST", f"{_ADMIN}/upload-incoming"): Rule(SESSION, "incoming.upload_incoming", "上傳照片"),
    ("GET", f"{_PICKUP}/status"): Rule(SESSION, "pickup_admin.get_pickup_status", "檢視取件狀態"),
    ("POST", f"{_PICKUP}/revoke"): Rule(SESSION, "pickup_admin.revoke_pickup", "停用一張照片的取件"),
    ("POST", f"{_PICKUP}/revoke-selected"): Rule(ADMIN, "pickup_admin.revoke_selected_pickups", "批次停用選取照片的取件", EVERY),
    ("POST", f"{_PICKUP}/reissue"): Rule(
        ADMIN, "pickup_admin.reissue_pickup", "補發取件碼", DEPENDS,
        when="目前可以取件：取件補發範圍 10 分鐘；已停用或暫停中：每次"),
    ("POST", f"{_PICKUP}/open"): Rule(ADMIN, "pickup_admin.open_held_pickups", "開放暫停中的取件", EVERY),
    ("GET", f"{_PICKUP}/sessions"): Rule(SESSION, "pickup_admin.list_pickup_sessions", "檢視限時場次"),
    ("POST", f"{_PICKUP}/sessions"): Rule(
        ADMIN, "pickup_admin.create_pickup_session", "建立限時場次", DEPENDS, when="收件方式不明：每次；其他情況：不需要"),
    ("POST", f"{_PICKUP}/sessions/change"): Rule(
        ADMIN, "pickup_admin.change_pickup_session", "結束、縮短或延長場次", DEPENDS,
        when="延長已過期的場次：每次；延長還沒過期的：取件延長範圍 10 分鐘；結束與縮短：不需要"),
    ("POST", f"{_PICKUP}/sessions/revoke"): Rule(ADMIN, "pickup_admin.revoke_pickup_session", "整場停用取件", EVERY),
    ("POST", f"{_PICKUP}/move"): Rule(
        ADMIN, "pickup_admin.move_photos_to_session", "移動照片的場次", DEPENDS,
        when="任何一張的期限變寬、重新開放或原本的期限不明：每次；全部收緊：不需要"),
    ("POST", f"{_PICKUP}/limit"): Rule(
        ADMIN, "pickup_admin.set_photo_limit", "指定單張取件期限", DEPENDS,
        when="已過期、超過期限才收到或原本的期限不明：每次；延長還沒過期的：取件延長範圍 10 分鐘；縮短：不需要"),
    ("POST", f"{_PICKUP}/clock"): Rule(ADMIN, "pickup_admin.confirm_host_clock", "確認主機時間", EVERY),
    ("POST", f"{_PICKUP}/upgrade"): Rule(ADMIN, "pickup_admin.confirm_upgrade", "確認第一次升級的既有照片", EVERY),
    ("POST", f"{_PICKUP}/intake"): Rule(ADMIN, "pickup_admin.set_intake_policy", "把收件方式改為不限期限", EVERY),
    ("POST", f"{_PICKUP}/replacement"): Rule(ADMIN, "pickup_admin.confirm_replacement", "確認被換掉的照片", EVERY),
    ("POST", f"{_ADMIN}/open-incoming-folder"): Rule(SESSION, "incoming.open_incoming_folder", "在主機上開啟照片資料夾"),
    ("GET", f"{_ADMIN}/gallery-settings"): Rule(SESSION, "gallery.get_gallery_settings", "檢視公開相簿設定"),
    ("POST", f"{_ADMIN}/gallery-settings"): Rule(
        SESSION, "gallery.update_gallery_settings", "修改公開相簿設定", DEPENDS, when="由關閉改為開啟：僅 `admin`，每次；其他修改：不需要"),

    # ── 首頁、模板與自拍 ──
    ("POST", config.ADMIN_FAVICON_ROUTE): Rule(SESSION, "site.upload_favicon", "上傳網站圖示"),
    ("DELETE", config.ADMIN_FAVICON_ROUTE): Rule(SESSION, "site.delete_favicon", "移除網站圖示"),
    ("GET", config.ADMIN_FAVICON_STATUS_ROUTE): Rule(SESSION, "site.get_favicon_status", "檢視網站圖示狀態"),
    ("POST", f"{_ADMIN}/upload-bg"): Rule(SESSION, "site.upload_bg", "上傳首頁底圖"),
    ("DELETE", f"{_ADMIN}/bg"): Rule(SESSION, "site.delete_bg", "移除首頁底圖"),
    ("GET", f"{_ADMIN}/bg-status"): Rule(SESSION, "site.get_bg_status", "檢視首頁底圖狀態"),
    ("POST", f"{_ADMIN}/index-text"): Rule(SESSION, "site.save_index_text", "修改首頁文字"),
    ("GET", f"{_ADMIN}/announcement-settings"): Rule(SESSION, "site.get_announcement_settings", "檢視公告設定"),
    ("POST", f"{_ADMIN}/announcement-settings"): Rule(SESSION, "site.update_announcement_settings", "修改系統公告"),
    ("POST", f"{_ADMIN}/fonts"): Rule(SESSION, "site.upload_font", "上傳字型"),
    ("DELETE", f"{_ADMIN}/fonts/{{filename}}"): Rule(SESSION, "site.delete_font", "刪除字型"),
    ("GET", f"{_ADMIN}/templates"): Rule(SESSION, "templates.list_templates", "檢視模板"),
    ("POST", f"{_ADMIN}/templates"): Rule(SESSION, "templates.upload_template", "上傳模板"),
    ("PUT", f"{_ADMIN}/templates/order"): Rule(SESSION, "templates.reorder_templates", "調整模板順序"),
    ("PUT", f"{_ADMIN}/templates/{{template_id}}"): Rule(SESSION, "templates.update_template", "修改模板"),
    ("DELETE", f"{_ADMIN}/templates/{{template_id}}"): Rule(SESSION, "templates.delete_template", "刪除模板"),
    ("POST", f"{_ADMIN}/templates/{{template_id}}/slots"): Rule(SESSION, "templates.update_template_slots", "修改模板槽位"),
    ("POST", f"{_ADMIN}/templates/replace-image"): Rule(SESSION, "templates.replace_template_image", "更換模板圖片"),
    ("GET", f"{_ADMIN}/templates/{{template_id}}/image"): Rule(SESSION, "templates.get_template_image_admin", "檢視模板圖片"),
    ("GET", f"{_ADMIN}/selfie-settings"): Rule(SESSION, "selfie.get_selfie_settings", "檢視自拍設定"),
    ("POST", f"{_ADMIN}/selfie-settings"): Rule(SESSION, "selfie.update_selfie_settings", "修改自拍設定"),

    # ── 對外連線與 LINE ──
    ("GET", config.API_ADMIN_TUNNEL_STATUS_ROUTE): Rule(SESSION, "tunnel.get_tunnel_status", "檢視通道狀態"),
    ("POST", config.API_ADMIN_TUNNEL_EVENT_ROUTE): Rule(ADMIN, "tunnel.open_event_mode", "開啟或延長活動模式", EVERY),
    ("DELETE", config.API_ADMIN_TUNNEL_EVENT_ROUTE): Rule(ADMIN, "tunnel.end_event_mode", "提早結束活動模式"),
    ("POST", config.API_ADMIN_TUNNEL_EXCEPTION_ROUTE): Rule(
        ADMIN, "tunnel.start_by_exception", "例外啟動通道（舊程序未確認結束）", EVERY),
    ("POST", config.API_ADMIN_TUNNEL_LEFTOVER_ROUTE): Rule(ADMIN, "tunnel.dismiss_leftovers", "解除舊通道程序的警告", EVERY),
    ("POST", config.API_ADMIN_TUNNEL_NOTICE_ROUTE): Rule(ADMIN, "tunnel.dismiss_policy_notice", "確認通道恢復政策的提醒"),
    ("GET", f"{_ADMIN}/ngrok/status"): Rule(SESSION, "ngrok.get_ngrok_status", "檢視 ngrok 狀態"),
    ("POST", f"{_ADMIN}/ngrok/domain"): Rule(ADMIN, "ngrok.save_ngrok_domain", "修改 ngrok 網域", SCOPED, _CONNECTIONS),
    ("POST", f"{_ADMIN}/ngrok/token"): Rule(ADMIN, "ngrok.save_ngrok_token", "修改 ngrok Token", SCOPED, _CONNECTIONS),
    ("DELETE", f"{_ADMIN}/ngrok/config"): Rule(ADMIN, "ngrok.clear_ngrok_config", "清除 ngrok 憑證", SCOPED, _CONNECTIONS),
    ("GET", f"{_ADMIN}/ngrok/traffic-policy"): Rule(ADMIN, "ngrok.get_ngrok_traffic_policy", "檢視 ngrok Traffic Policy"),
    ("POST", f"{_ADMIN}/ngrok/traffic-policy/validate"): Rule(
        ADMIN, "ngrok.validate_ngrok_traffic_policy", "檢查 ngrok Traffic Policy 的內容"),
    ("PUT", f"{_ADMIN}/ngrok/traffic-policy"): Rule(ADMIN, "ngrok.save_ngrok_traffic_policy", "修改 ngrok Traffic Policy", EVERY),
    ("POST", f"{_ADMIN}/ngrok/start"): Rule(ADMIN, "ngrok.start_ngrok", "啟動 ngrok", SCOPED, _CONNECTIONS),
    ("POST", f"{_ADMIN}/ngrok/stop"): Rule(SESSION, "ngrok.stop_ngrok", "停止 ngrok"),
    ("GET", f"{_ADMIN}/cloudflare/status"): Rule(SESSION, "cloudflare.get_cloudflare_status", "檢視 Cloudflare Tunnel 狀態"),
    ("POST", f"{_ADMIN}/cloudflare/config"): Rule(
        ADMIN, "cloudflare.save_cloudflare_config", "修改 Cloudflare Tunnel 設定", SCOPED, _CONNECTIONS),
    ("DELETE", f"{_ADMIN}/cloudflare/config"): Rule(
        ADMIN, "cloudflare.clear_cloudflare_config", "清除 Cloudflare Tunnel 憑證", SCOPED, _CONNECTIONS),
    ("POST", f"{_ADMIN}/cloudflare/install"): Rule(
        ADMIN, "cloudflare.install_cloudflared", "下載 cloudflared", SCOPED, _CONNECTIONS),
    ("POST", f"{_ADMIN}/cloudflare/start"): Rule(
        ADMIN, "cloudflare.start_cloudflare", "啟動 Cloudflare Tunnel", SCOPED, _CONNECTIONS),
    ("POST", f"{_ADMIN}/cloudflare/stop"): Rule(SESSION, "cloudflare.stop_cloudflare", "停止 Cloudflare Tunnel"),
    ("GET", f"{_ADMIN}/line/config"): Rule(SESSION, "line.get_line_config", "檢視 LINE 狀態"),
    ("POST", f"{_ADMIN}/line/config"): Rule(ADMIN, "line.save_line_config", "儲存 LINE 憑證", SCOPED, _CONNECTIONS),
    ("DELETE", f"{_ADMIN}/line/config"): Rule(ADMIN, "line.clear_line_config", "清除 LINE 憑證", SCOPED, _CONNECTIONS),
    ("POST", f"{_ADMIN}/line/verify"): Rule(SESSION, "line.verify_line_config", "測試 LINE 連線"),

    # ── 系統 ──
    ("GET", config.API_ADMIN_SYSTEM_SETTINGS_ROUTE): Rule(ADMIN, "settings.get_system_settings", "查看系統參數"),
    ("PUT", config.API_ADMIN_SYSTEM_SETTINGS_ROUTE): Rule(
        ADMIN, "settings.update_system_settings", "修改系統參數", FIELDS, _CONNECTIONS),
    ("GET", config.API_ADMIN_STATS_ROUTE): Rule(SESSION, "stats.get_stats", "檢視活動統計"),
    ("POST", f"{config.API_ADMIN_STATS_ROUTE}/reset"): Rule(ADMIN, "stats.reset_stats", "將活動統計歸零"),
    ("GET", f"{_ADMIN}/storage-status"): Rule(SESSION, "stats.get_storage_status", "檢視磁碟空間"),
    ("GET", f"{_ADMIN}/diagnostics"): Rule(ADMIN, "system.get_diagnostics", "查看系統效能"),
    ("GET", config.API_ADMIN_LOGS_ROUTE): Rule(ADMIN, "logs.get_system_logs", "檢視系統日誌"),
    ("GET", config.API_ADMIN_LOGS_DOWNLOAD_ROUTE): Rule(ADMIN, "logs.download_system_logs", "下載系統日誌"),
    ("GET", config.API_ADMIN_AUDIT_ROUTE): Rule(ADMIN, "logs.get_audit_log", "檢視操作紀錄"),
    ("GET", config.API_ADMIN_AUDIT_DOWNLOAD_ROUTE): Rule(ADMIN, "logs.download_audit_log", "下載操作紀錄"),
}


# ── 路由與分類是否相符 ────────────────────────────────────────

def _handler(route: BaseRoute) -> str:
    if isinstance(route, Mount):
        return route.name
    endpoint = getattr(route, "endpoint", None)
    module, name = getattr(endpoint, "__module__", ""), getattr(endpoint, "__qualname__", "")
    return f"{module.removeprefix('app.routes.')}.{name}"


def _dependencies(route: BaseRoute) -> List[Any]:
    dependant = getattr(route, "dependant", None)
    return [item.call for item in dependant.dependencies] if dependant else []


def problem(method: str, route: BaseRoute) -> Optional[str]:
    """這個路由不能使用的原因；None 代表已正確分類。"""
    path = getattr(route, "path", "")
    rule = ROUTES.get((method, path))
    if rule is None:
        return "沒有登記安全分類"
    if rule.handler != _handler(route):
        return f"登記的處理函式是 {rule.handler}，實際是 {_handler(route)}"
    connected = _dependencies(route)
    if rule.check in (EVERY, FIELDS, DEPENDS) and step_up.every_time not in connected:
        return "沒有接上每次再次驗證"
    if rule.check == SCOPED and step_up.within(rule.scope) not in connected:
        return f"沒有接上「{rule.scope}」範圍的再次驗證"
    if rule.access != PUBLIC and method != WEBSOCKET and not request_security.is_admin_path(path):
        return "網址不在來源與 CSRF 檢查的範圍內"
    return None


def methods_of(route: BaseRoute) -> List[str]:
    if isinstance(route, Mount):
        return [MOUNT]
    if isinstance(route, WebSocketRoute):
        return [WEBSOCKET]
    return sorted(getattr(route, "methods", None) or [""])


def problems(routes: Iterable[BaseRoute]) -> List[str]:
    return [
        f"{method} {getattr(route, 'path', route)}：{reason}"
        for route in routes for method in methods_of(route) if (reason := problem(method, route))
    ]


def needs_csrf(method: str, rule: Rule) -> bool:
    return rule.access != PUBLIC and method in ("POST", "PUT", "PATCH", "DELETE")


# ── 執行功能前的檢查 ──────────────────────────────────────────

def _matched(scope: Dict[str, Any]) -> Optional[BaseRoute]:
    """接下來會執行的路由。與 Starlette 相同：第一個完全符合的；都不符合時交給它回 404 或 405。"""
    for route in scope["app"].router.routes:
        if route.matches(scope)[0] == Match.FULL:
            return route
    return None


def _refusal(rule: Rule, connection: HTTPConnection) -> Optional[JSONResponse]:
    if rule.access not in (SESSION, ADMIN) or rule.own_login_check:
        return None
    # 閒置期限由路由決定要不要延長：頁面在背景定時查詢的不延長
    username = auth.validate_session(connection.cookies.get(config.SESSION_COOKIE_NAME), touch=False)
    if not username:
        return JSONResponse({"detail": "請先登入"}, status_code=401)
    if rule.access == ADMIN and username != config.SUPER_ADMIN_USERNAME:
        return JSONResponse({"detail": f"僅 admin 可{rule.name}"}, status_code=403)
    return None


def _only_after_confirmation(scope: Dict[str, Any], send):
    """每次驗證的操作：沒有真的通過再次驗證，就不送出成功的回應（例如金鑰）。正常不會發生，代表路由漏了 confirm()。"""
    refused = False

    async def checked(message) -> None:
        nonlocal refused
        if message["type"] == "http.response.start" and message["status"] < 400:
            confirmation = scope.get("state", {}).get("confirmation")
            if confirmation is None or not confirmation.confirmed:
                refused = True
                logger.error("✗ 已攔下 %s %s 的回應：沒有完成再次驗證", scope["method"], scope["path"])
                await JSONResponse({"detail": "這個操作沒有完成再次驗證，已拒絕"}, status_code=403)(scope, _no_body, send)
        if not refused:
            await send(message)

    return checked


async def _no_body():
    return {"type": "http.request", "body": b"", "more_body": False}


class RouteSecurityMiddleware:
    """最內層的 middleware：HTTP 與 WebSocket 都在執行功能之前經過這裡。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        route = _matched(scope) if scope["type"] in ("http", "websocket") else None
        if route is None:
            await self.app(scope, receive, send)
            return
        websocket = scope["type"] == "websocket"
        method = WEBSOCKET if websocket else MOUNT if isinstance(route, Mount) else scope["method"]
        if reason := problem(method, route):
            logger.error("✗ 已拒絕 %s %s：%s", method, getattr(route, "path", ""), reason)
            if websocket:
                await send({"type": "websocket.close", "code": 1008})
                return
            await JSONResponse({"detail": "這個功能沒有登記安全分類，已拒絕"}, status_code=403)(scope, receive, send)
            return
        rule = ROUTES[method, route.path]
        refusal = None if websocket else _refusal(rule, Request(scope))
        if rule.check == EVERY:
            send = _only_after_confirmation(scope, send)
        await (refusal or self.app)(scope, receive, send)


# ── 文件 ────────────────────────────────────────────────────

_ACCESS_TEXT = {PUBLIC: "公開", PRE_LOGIN: "登入前", SESSION: "任何帳號", ADMIN: "僅 `admin`"}
_CHECK_TEXT = {NONE: "—", EVERY: "每次", SCOPED: "10 分鐘", FIELDS: "依欄位", DEPENDS: "依情況", TICKET: "前一步的憑證"}
_SCOPE_TEXT = {"": "—", _ACCOUNTS: "帳號管理", _CONNECTIONS: "連線與防護設定"}


def table() -> str:
    """docs/admin-api.md 的清單（不含公開功能）。"""
    lines = ["| 方法 | 路由 | 功能 | 帳號權限 | 需要登入 | 再次驗證 | 授權範圍 | CSRF |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for (method, path), rule in ROUTES.items():
        if rule.access != PUBLIC:
            cells = (
                method, f"`{path}`", rule.name, _ACCESS_TEXT[rule.access], "是" if rule.access in (SESSION, ADMIN) else "否",
                f"{_CHECK_TEXT[rule.check]}（{rule.when}）" if rule.when else _CHECK_TEXT[rule.check], _SCOPE_TEXT[rule.scope], "是" if needs_csrf(method, rule) else "否",
            )
            lines.append(f"| {' | '.join(cells)} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(table(), end="")
