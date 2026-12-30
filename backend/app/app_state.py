"""全程式共用的執行狀態：日誌、操作紀錄、系統參數、備份與還原工作、維護模式。"""

import asyncio
import contextvars
import json
import logging
import os
from typing import Any, Dict, List, Optional

from app import config, ngrok_policy, settings_record
from app.audit_log import AuditLog
from app.backup_jobs import BackupJobManager
from app.log_store import LogStore, Redactor, redact_handlers
from app.restore_jobs import RestoreManager
from app.runtime_settings import RuntimeSettings

logging.basicConfig(level=getattr(logging, config.LOG_LEVEL), format=config.LOG_FORMAT)
logger = logging.getLogger(__name__)


def _log_secret_values() -> List[str]:
    """日誌中要遮蔽的已知憑證值（環境變數與 storage 中的 LINE、ngrok、Cloudflare 設定）。不得在此寫日誌。"""
    values = [os.getenv(name, "") for name in (
        "NGROK_AUTHTOKEN", "NGROK_AUTH_TOKEN", "LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN",
        "PB_INITIAL_ADMIN_PASSWORD", "CLOUDFLARE_TUNNEL_TOKEN",
    )]
    for path, keys in ((config.LINE_CONFIG_FILE, ("channel_secret", "channel_access_token")),
                       (config.NGROK_CONFIG_FILE, ("auth_token",)),
                       (config.CLOUDFLARE_CONFIG_FILE, ("token",))):
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(cfg, dict):
            values.extend(str(cfg.get(key) or "") for key in keys)
    try:
        values.extend(ngrok_policy.secret_values(ngrok_policy.load_policy_text(config.NGROK_TRAFFIC_POLICY_FILE)))
    except (OSError, ValueError):
        pass
    return [value.strip() for value in values if value and value.strip()]


# ── 系統日誌檔（後台「維護 → 系統日誌」檢視與下載；stderr／journald 輸出照舊）──
log_redactor = Redactor(config.LOG_REDACT_CODE_PATH_PREFIXES, _log_secret_values)
log_store = LogStore(
    config.LOG_DIR, config.LOG_FILE_NAME, config.LOG_FILE_MAX_BYTES, config.LOG_FILE_BACKUP_COUNT,
    config.LOG_FORMAT, log_redactor,
    skip_access_paths=(config.API_ADMIN_LOGS_ROUTE, config.API_ADMIN_TUNNEL_STATUS_ROUTE),
)
_log_sources = [logging.getLogger()] + [logging.getLogger(name) for name in config.LOG_FILE_EXTRA_LOGGERS]
# uvicorn 的存取紀錄含完整取件網址：輸出到終端機／journald 前同樣要遮蔽
redact_handlers(_log_sources, log_redactor)
if config.LOG_FILE_ENABLED:
    if not log_store.install(_log_sources):
        logger.warning("⚠ %s；後台將無法檢視系統日誌", log_store.error)

# ── 後台操作紀錄（安全 → 操作紀錄）：與系統日誌同放在 LOG_DIR，不進備份、不被重置清除 ──
audit_log = AuditLog(
    config.LOG_DIR, config.AUDIT_LOG_FILE_NAME, config.AUDIT_LOG_MAX_BYTES, config.AUDIT_LOG_BACKUP_COUNT,
    english_actions={key: english for key, (_, english) in config.AUDIT_ACTION_LABELS.items()},
)
# 每個請求一份可變的 dict：路由用 audit_note() 補充操作者（登入）或說明，middleware 寫入時一併記錄。
# BaseHTTPMiddleware 在子工作執行路由，contextvar 本身的重新設定傳不回來，所以改內容而不換物件。
audit_ctx: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("pb_audit", default=None)


def audit_note(*, actor: Optional[str] = None, **detail: Any) -> None:
    note = audit_ctx.get()
    if note is None:
        return
    if actor is not None:
        note["actor"] = actor
    note.setdefault("detail", {}).update(detail)


def audit_executed() -> None:
    """操作已經生效：之後即使回覆 409（結果又被別人改變），也要留下操作紀錄。"""
    note = audit_ctx.get()
    if note is not None:
        note["executed"] = True


# ── 後台可即時調整的系統參數（環境變數優先，其次 storage/system_settings.json）──
runtime_settings = RuntimeSettings(config.SYSTEM_SETTING_SPECS, config.SYSTEM_SETTINGS_FILE, record=settings_record)


def setting(key: str) -> Any:
    return runtime_settings.get(key)


def apply_runtime_settings() -> None:
    """把需要額外套用的參數同步到對應元件（啟動、儲存、還原與重置後呼叫）。"""
    runtime_settings.report_problem()
    logging.getLogger().setLevel(getattr(logging, setting("log_level")))
    restore_jobs.window_seconds = setting("backup_restore_window_seconds")


# ── 後台加密備份 ───────────────────────────────────────────────
backup_jobs = BackupJobManager(
    config.BACKUP_WORK_DIR,
    config.STORAGE_DIR,
    ttl_seconds=config.BACKUP_DOWNLOAD_TTL_SECONDS,
    free_space_margin=config.BACKUP_FREE_SPACE_MARGIN_BYTES,
    filename_prefix=config.BACKUP_FILENAME_PREFIX,
    extension=config.BACKUP_FILE_EXTENSION,
    key_extension=config.BACKUP_KEY_FILE_EXTENSION,
)
restore_jobs = RestoreManager(
    config.BACKUP_WORK_DIR, config.BACKUP_RESTORE_UPLOAD_TTL_SECONDS,
    window_seconds=setting("backup_restore_window_seconds"),
)
apply_runtime_settings()

# 還原期間的維護模式：除還原狀態與存活檢查外，所有 HTTP 請求回傳 503
maintenance_active = False
reset_active = False  # 系統重置進行中（見 storage_jobs.py）
inflight_requests = 0
restore_task: Optional["asyncio.Task[None]"] = None
