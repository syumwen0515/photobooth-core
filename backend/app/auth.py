import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from app.config import (
    ACCOUNT_NAME_PATTERN,
    ACCOUNT_PASSWORD_MIN_LENGTH,
    INITIAL_ADMIN_PASSWORD,
    INITIAL_ADMIN_PASSWORD_FILE,
    INITIAL_ADMIN_PASSWORD_MIN_LENGTH,
    SESSION_IDLE_TTL_HOURS,
    SESSION_MAX_TTL_HOURS,
    SUPER_ADMIN_USERNAME,
)
from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)

_ACCOUNTS_FILE: Optional[Path] = None
_sessions: dict = {}

_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_LOCKOUT_MINUTES = 10
_failed_logins: dict = {}  # (username, scope) → {"count": int, "first_at": datetime}
# 每小時清理之間的上限：帳號名稱可任意填，沒有上限時大量隨機名稱會讓這張表一直長大
_FAILED_LOGINS_MAX_ENTRIES = 10_000

_PBKDF2_ITERATIONS = 260_000
_DUMMY_SALT = secrets.token_hex(16)


def init(accounts_file: Path) -> None:
    global _ACCOUNTS_FILE
    _ACCOUNTS_FILE = accounts_file
    _ensure_default_account()
    _cleanup_stale_initial_password_file()


# ── 密碼雜湊（PBKDF2-HMAC-SHA256，向下相容舊 SHA-256）──────────

def _hash_password_pbkdf2(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), _PBKDF2_ITERATIONS
    )
    return base64.b64encode(dk).decode("ascii")


def _hash_password_sha256(password: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}{password}".encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: str) -> str:
    return _hash_password_pbkdf2(password, salt)


def _verify_password(password: str, account: dict) -> bool:
    algo = account.get("algo", "sha256")
    if algo == "pbkdf2":
        return hmac.compare_digest(account["password_hash"], _hash_password_pbkdf2(password, account["salt"]))
    # 舊 SHA-256 帳號：驗證成功後自動升級。SHA-256 只要幾微秒，另外跑一次 PBKDF2，
    # 讓回應時間與一般帳號、不存在的帳號一致，無法從時間分辨帳號種類或是否存在
    _hash_password_pbkdf2(password, _DUMMY_SALT)
    return hmac.compare_digest(account["password_hash"], _hash_password_sha256(password, account["salt"]))


def _upgrade_to_pbkdf2(username: str, password: str) -> None:
    """舊 SHA-256 帳號登入成功後，靜默升級為 PBKDF2。"""
    accounts = _load_accounts()
    for acc in accounts:
        if acc["username"] == username and acc.get("algo", "sha256") == "sha256":
            acc["salt"] = secrets.token_hex(16)
            acc["password_hash"] = _hash_password_pbkdf2(password, acc["salt"])
            acc["algo"] = "pbkdf2"
            _save_accounts(accounts)
            return


# ── 帳號持久化 ───────────────────────────────────────────────

def _load_accounts() -> list:
    if not _ACCOUNTS_FILE or not _ACCOUNTS_FILE.exists():
        return []
    try:
        accounts = json.loads(_ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("無法讀取帳號資料，拒絕初始化新帳號: %s", exc)
        raise RuntimeError("帳號資料無法讀取，請先從備份復原") from exc
    if not isinstance(accounts, list) or any(
        not isinstance(account, dict)
        or any(not isinstance(account.get(field), str) for field in ("username", "password_hash", "salt"))
        for account in accounts
    ):
        logger.error("帳號資料格式無效，拒絕初始化新帳號")
        raise RuntimeError("帳號資料格式無效，請先從備份復原")
    return accounts


def _save_accounts(accounts: list) -> None:
    atomic_write_json(_ACCOUNTS_FILE, accounts)


def _ensure_default_account() -> None:
    accounts = _load_accounts()
    admin_account = next((account for account in accounts if account["username"] == "admin"), None)
    if accounts and not (admin_account and _verify_password("admin", admin_account)):
        return

    password = INITIAL_ADMIN_PASSWORD
    generated = not password
    if generated:
        password = secrets.token_urlsafe(18)
    elif len(password) < INITIAL_ADMIN_PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"PB_INITIAL_ADMIN_PASSWORD 至少需要 {INITIAL_ADMIN_PASSWORD_MIN_LENGTH} 個字元"
        )

    salt = secrets.token_hex(16)
    new_admin = {
        "username": "admin",
        "password_hash": _hash_password_pbkdf2(password, salt),
        "salt": salt,
        "algo": "pbkdf2",
    }
    if accounts:
        accounts = [new_admin if account["username"] == "admin" else account for account in accounts]
    else:
        accounts = [new_admin]
    _save_accounts(accounts)

    if generated:
        _publish_generated_password(password)
    else:
        _remove_initial_password_file()


def _write_private_file(path: Path, text: str) -> None:
    """建立只有服務帳號可讀寫（0600）的檔案；先建暫存檔再換名，避免讀到寫一半的內容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)  # 不受 umask 影響
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _publish_generated_password(password: str) -> None:
    """把隨機產生的初次密碼交給管理者，但不經過 logging（日誌檔與後台「系統日誌」都看不到）。

    優先寫入 0600 檔案；寫不進去時才直接印到 stderr（systemd 下進 journald，Windows 下在主控台視窗）。
    """
    path = INITIAL_ADMIN_PASSWORD_FILE
    try:
        _write_private_file(path, password + "\n")
    except OSError as exc:
        logger.warning("無法寫入初次啟動密碼檔 %s（%s），改為只輸出到主控台（stderr）", path, exc)
        print(f"初次啟動管理員密碼（請立即保存，不會寫進日誌檔）：{password}", file=sys.stderr, flush=True)
        return
    logger.warning(
        "已產生初次啟動管理員密碼，存放於 %s（僅服務帳號可讀）。登入帳號 admin 並修改密碼後，此檔會自動刪除",
        path,
    )


def _remove_initial_password_file() -> None:
    try:
        INITIAL_ADMIN_PASSWORD_FILE.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("無法刪除初次啟動密碼檔 %s：%s，請手動刪除", INITIAL_ADMIN_PASSWORD_FILE, exc)


def _cleanup_stale_initial_password_file() -> None:
    """admin 已改過密碼（檔案內的密碼不再有效）時，刪掉遺留的初次密碼檔。"""
    path = INITIAL_ADMIN_PASSWORD_FILE
    if not path.exists():
        return
    try:
        stored = path.read_text(encoding="utf-8").strip()
    except OSError:
        return
    admin = next((a for a in _load_accounts() if a["username"] == SUPER_ADMIN_USERNAME), None)
    if admin is None or not stored or not _verify_password(stored, admin):
        _remove_initial_password_file()


# ── 登入失敗鎖定 ─────────────────────────────────────────────
# 失敗次數以「帳號＋嘗試來源」為單位：登入用來源 IP，已登入後的密碼再確認用 CONFIRM_SCOPE。
# 只以帳號為單位時，任何人送 5 次錯誤密碼就能把固定名稱的 admin 一直鎖在外面。

CONFIRM_SCOPE = "confirm"


def _attempt_key(username: str, scope: str) -> tuple:
    return (username, scope)


def _is_locked_out(username: str, scope: str = "") -> bool:
    key = _attempt_key(username, scope)
    record = _failed_logins.get(key)
    if not record:
        return False
    if datetime.now() - record["first_at"] > timedelta(minutes=_LOGIN_LOCKOUT_MINUTES):
        _failed_logins.pop(key, None)
        return False
    return record["count"] >= _LOGIN_MAX_ATTEMPTS


def _record_failed_login(username: str, scope: str = "") -> None:
    key = _attempt_key(username, scope)
    record = _failed_logins.get(key)
    if not record or datetime.now() - record["first_at"] > timedelta(minutes=_LOGIN_LOCKOUT_MINUTES):
        if key not in _failed_logins and len(_failed_logins) >= _FAILED_LOGINS_MAX_ENTRIES:
            _make_room_for_failed_login()
        _failed_logins[key] = {"count": 1, "first_at": datetime.now()}
    else:
        record["count"] += 1


def _make_room_for_failed_login() -> None:
    """表滿時先清過期紀錄；仍然滿就丟掉最舊、尚未達鎖定門檻的紀錄，已鎖定的帳號保持鎖定。"""
    cleanup_failed_logins()
    overflow = len(_failed_logins) - _FAILED_LOGINS_MAX_ENTRIES + 1
    if overflow <= 0:
        return
    candidates = sorted(
        (record["first_at"], key)
        for key, record in _failed_logins.items()
        if record["count"] < _LOGIN_MAX_ATTEMPTS
    )
    for _, key in candidates[:overflow]:
        del _failed_logins[key]


def _clear_failed_logins(username: str, scope: str = "") -> None:
    _failed_logins.pop(_attempt_key(username, scope), None)


def cleanup_failed_logins() -> int:
    """移除已超過鎖定時間的失敗紀錄（由每小時清理工作呼叫），回傳移除數量。"""
    cutoff = datetime.now() - timedelta(minutes=_LOGIN_LOCKOUT_MINUTES)
    stale = [key for key, record in _failed_logins.items() if record["first_at"] < cutoff]
    for key in stale:
        del _failed_logins[key]
    return len(stale)


def verify_credentials(username: str, password: str, scope: str = "") -> bool:
    """驗證帳密；scope 決定失敗次數記在哪個來源（見 _attempt_key）。"""
    if _is_locked_out(username, scope):
        return False
    for acc in _load_accounts():
        if acc["username"] == username:
            if _verify_password(password, acc):
                _clear_failed_logins(username, scope)
                # 舊帳號靜默升級
                if acc.get("algo", "sha256") == "sha256":
                    _upgrade_to_pbkdf2(username, password)
                return True
            _record_failed_login(username, scope)
            return False
    # 帳號不存在也跑一次 PBKDF2，避免以回應時間判斷帳號是否存在
    _hash_password_pbkdf2(password, _DUMMY_SALT)
    _record_failed_login(username, scope)
    return False


def is_account_locked(username: str, scope: str = "") -> bool:
    return _is_locked_out(username, scope)


# ── Session 管理 ─────────────────────────────────────────────

def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    _sessions[token] = {"username": username, "created_at": now, "last_seen_at": now}
    return token


def validate_session(token: Optional[str], *, touch: bool = True) -> Optional[str]:
    if not token or token not in _sessions:
        return None
    sess = _sessions[token]
    now = datetime.now()
    last_seen_at = sess.get("last_seen_at", sess["created_at"])
    if (
        now - sess["created_at"] >= timedelta(hours=SESSION_MAX_TTL_HOURS)
        or now - last_seen_at >= timedelta(hours=SESSION_IDLE_TTL_HOURS)
    ):
        del _sessions[token]
        return None
    if touch:
        sess["last_seen_at"] = now
    return sess["username"]


def session_remaining_seconds(token: Optional[str]) -> float:
    if not validate_session(token, touch=False):
        return 0.0
    sess = _sessions[token]
    deadline = min(
        sess["created_at"] + timedelta(hours=SESSION_MAX_TTL_HOURS),
        sess.get("last_seen_at", sess["created_at"]) + timedelta(hours=SESSION_IDLE_TTL_HOURS),
    )
    remaining = (deadline - datetime.now()).total_seconds()
    if remaining <= 0:
        # validate_session 與這裡各自讀一次時鐘：剛好跨過期限時（Windows 時鐘粒度約 15 ms 更容易發生）
        # 前者仍判定有效，這裡要負責把過期的 session 移除，不能只回傳 0
        _sessions.pop(token, None)
        return 0.0
    return remaining


def destroy_session(token: str) -> None:
    _sessions.pop(token, None)


def destroy_user_sessions(username: str) -> None:
    for token, session in list(_sessions.items()):
        if session["username"] == username:
            del _sessions[token]


def expire_sessions() -> list[str]:
    """移除閒置或超過最長壽命的 Session，並回傳已移除的 token。"""
    now = datetime.now()
    idle_cutoff = now - timedelta(hours=SESSION_IDLE_TTL_HOURS)
    max_cutoff = now - timedelta(hours=SESSION_MAX_TTL_HOURS)
    expired = [
        token for token, session in _sessions.items()
        if session["created_at"] <= max_cutoff
        or session.get("last_seen_at", session["created_at"]) <= idle_cutoff
    ]
    for t in expired:
        del _sessions[t]
    return expired


def cleanup_expired_sessions() -> int:
    """清理過期 session，回傳清除數量。"""
    return len(expire_sessions())


# ── 帳號 CRUD ────────────────────────────────────────────────

def get_accounts() -> list[str]:
    return [a["username"] for a in _load_accounts()]


def add_account(username: str, password: str) -> tuple[bool, str]:
    if not ACCOUNT_NAME_PATTERN.fullmatch(username):
        return False, "帳號名稱需要 2 到 32 個字，只能使用中文、英文、數字、底線（_）、連字號（-）與點（.）"
    if len(password) < ACCOUNT_PASSWORD_MIN_LENGTH:
        return False, f"密碼至少需要 {ACCOUNT_PASSWORD_MIN_LENGTH} 個字元"
    accounts = _load_accounts()
    if any(a["username"] == username for a in accounts):
        return False, "帳號已存在"
    salt = secrets.token_hex(16)
    accounts.append({
        "username": username,
        "password_hash": _hash_password_pbkdf2(password, salt),
        "salt": salt,
        "algo": "pbkdf2",
    })
    _save_accounts(accounts)
    return True, "帳號新增成功"


def delete_account(username: str) -> tuple[bool, str]:
    if username == SUPER_ADMIN_USERNAME:
        return False, "無法刪除最高管理者帳號"
    accounts = _load_accounts()
    if len(accounts) <= 1:
        return False, "至少需保留一組帳號"
    new_accounts = [a for a in accounts if a["username"] != username]
    if len(new_accounts) == len(accounts):
        return False, "帳號不存在"
    _save_accounts(new_accounts)
    destroy_user_sessions(username)
    return True, "帳號已刪除"


def change_password(username: str, new_password: str) -> tuple[bool, str]:
    if len(new_password) < ACCOUNT_PASSWORD_MIN_LENGTH:
        return False, f"密碼至少需要 {ACCOUNT_PASSWORD_MIN_LENGTH} 個字元"
    accounts = _load_accounts()
    for acc in accounts:
        if acc["username"] == username:
            acc["salt"] = secrets.token_hex(16)
            acc["password_hash"] = _hash_password_pbkdf2(new_password, acc["salt"])
            acc["algo"] = "pbkdf2"
            _save_accounts(accounts)
            destroy_user_sessions(username)
            if username == SUPER_ADMIN_USERNAME:
                _remove_initial_password_file()
            return True, "密碼已更新"
    return False, "帳號不存在"
