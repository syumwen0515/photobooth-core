"""帳號、密碼與登入狀態。

每個帳號有不變的 user_id 與只增不減的 auth_version。登入時記下兩者，之後每次使用都和帳號檔比對：
改密碼、改 MFA 或在伺服器上重設會讓版本加 1，舊的登入（包含其他程序改的）就在下一次檢查時失效。
"""

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, NamedTuple, Optional

from app import account_lock, mfa_codes, private_dir
from app.config import (
    ACCOUNT_FILE_RETRIES,
    ACCOUNT_FILE_RETRY_SECONDS,
    ACCOUNT_NAME_PATTERN,
    ACCOUNT_PASSWORD_MAX_LENGTH,
    ACCOUNT_PASSWORD_MIN_LENGTH,
    INITIAL_ADMIN_PASSWORD,
    INITIAL_ADMIN_PASSWORD_FILE,
    INITIAL_ADMIN_PASSWORD_MIN_LENGTH,
    SESSION_IDLE_TTL_HOURS,
    SESSION_MAX_TTL_HOURS,
    SUPER_ADMIN_USERNAME,
)
from app.persistence import atomic_write_json, caller_retries

logger = logging.getLogger(__name__)

_ACCOUNTS_FILE: Optional[Path] = None
_sessions: dict = {}
# 「確認授權仍有效並寫入」與「撤銷登入或短效憑證」共用的鎖，兩者一定有先後：先寫入，撤銷就等寫入完成；
# 先撤銷，寫入就被拒絕。順序固定是帳號鎖在外、這個鎖在內，持有這個鎖時不可再取得帳號鎖。
revocations = threading.RLock()

_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_LOCKOUT_MINUTES = 10
_failed_logins: dict = {}  # (username, scope) → {"count": int, "first_at": datetime}
# 每小時清理之間的上限：帳號名稱可任意填，沒有上限時大量隨機名稱會讓這張表一直長大
_FAILED_LOGINS_MAX_ENTRIES = 10_000

_PBKDF2_ITERATIONS = 260_000
_DUMMY_SALT = secrets.token_hex(16)


class AccountsUnavailableError(RuntimeError):
    """帳號檔無法讀取或內容損壞：拒絕所有需要登入的操作，不沿用舊資料。"""


class SessionRevokedError(RuntimeError):
    """操作執行前，這個登入已經失效。"""


class Identity(NamedTuple):
    """通過驗證當時的帳號與版本。"""
    username: str
    user_id: str
    auth_version: int


def use_file(accounts_file: Path) -> None:
    """指定帳號檔，不建立也不修改；伺服器指令使用。"""
    global _ACCOUNTS_FILE
    _ACCOUNTS_FILE = accounts_file


def init(accounts_file: Path) -> None:
    use_file(accounts_file)
    try:
        _ensure_default_account()
        _assign_missing_ids()
    except (private_dir.PrivateDirError, account_lock.AccountLockError) as exc:
        # 客人拍照與取件不需要帳號，服務照常啟動；後台登入會被拒絕，直到在主機上修正
        logger.error("✗ 帳號資料無法更新，後台暫時不能登入：%s", exc)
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


def _upgrade_account(verified: dict, password: str) -> Optional[dict]:
    """登入成功後補齊舊帳號：SHA-256 升級為 PBKDF2，並補上 user_id。驗證後帳號已被改過時回傳 None。"""
    upgraded = new_password_fields(password)
    with edit_accounts() as edit:
        account = edit.find(verified["username"])
        if account is None or account["password_hash"] != verified["password_hash"]:
            return None
        if account.get("algo", "sha256") == "sha256":
            account.update(upgraded)
        edit.save()
        return account


def new_password_fields(password: str) -> dict:
    salt = secrets.token_hex(16)
    return {"password_hash": _hash_password_pbkdf2(password, salt), "salt": salt, "algo": "pbkdf2"}


# ── 帳號持久化 ───────────────────────────────────────────────

def _valid_mfa(mfa: Any) -> bool:
    if mfa is None:
        return True
    return (
        isinstance(mfa, dict)
        and isinstance(mfa.get("secret"), dict)
        and type(mfa.get("last_step")) is int
        and isinstance(mfa.get("recovery"), list)
        and all(mfa_codes.valid_hash_record(record) for record in mfa["recovery"])
    )


def _valid_account(account: Any) -> bool:
    """MFA 或版本資料壞掉時整份視為無效，不可當成「沒有開啟 MFA」。"""
    if not isinstance(account, dict):
        return False
    version = account.get("auth_version", 1)
    return (
        all(isinstance(account.get(field), str) for field in ("username", "password_hash", "salt"))
        and isinstance(account.get("user_id", ""), str)
        and type(version) is int and version >= 1
        and _valid_mfa(account.get("mfa"))
    )


def parse_accounts(raw: bytes) -> list:
    try:
        accounts = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        logger.error("無法讀取帳號資料，拒絕初始化新帳號: %s", exc)
        raise AccountsUnavailableError("帳號資料無法讀取，請先從備份復原") from exc
    if not isinstance(accounts, list) or not all(_valid_account(account) for account in accounts):
        logger.error("帳號資料格式無效，拒絕初始化新帳號")
        raise AccountsUnavailableError("帳號資料格式無效，請先從備份復原")
    return accounts


def _stamp(info: os.stat_result) -> tuple:
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def _read_accounts_file() -> tuple:
    """回傳 (檔案戳記, 帳號)。檔案整份替換，所以從同一個開啟的檔案取得的戳記與內容一定相符。"""
    for attempt in range(ACCOUNT_FILE_RETRIES):
        try:
            with open(_ACCOUNTS_FILE, "rb") as source:
                return _stamp(os.fstat(source.fileno())), parse_accounts(source.read())
        except PermissionError:
            if attempt == ACCOUNT_FILE_RETRIES - 1:
                raise
            time.sleep(ACCOUNT_FILE_RETRY_SECONDS)
    raise AssertionError("unreachable")


def _load_accounts() -> list:
    if not _ACCOUNTS_FILE:
        return []
    try:
        return _read_accounts_file()[1]
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.error("無法讀取帳號資料，拒絕初始化新帳號: %s", exc)
        raise AccountsUnavailableError("帳號資料無法讀取，請先從備份復原") from exc


class _Snapshot(NamedTuple):
    path: Path
    stamp: tuple
    accounts: Dict[str, dict]


_snapshot: Optional[_Snapshot] = None


def current_accounts() -> Dict[str, dict]:
    """目前的帳號（名稱 → 資料）。每次都查詢檔案狀態，其他程序改過就重新讀取；讀不到時拋出例外。"""
    global _snapshot
    try:
        if not _ACCOUNTS_FILE:
            raise FileNotFoundError("帳號資料尚未載入")
        cached = _snapshot
        if cached and cached.path == _ACCOUNTS_FILE and cached.stamp == _stamp(os.stat(_ACCOUNTS_FILE)):
            return cached.accounts
        stamp, accounts = _read_accounts_file()
    except OSError as exc:
        raise AccountsUnavailableError("帳號資料暫時無法讀取，請稍後再試") from exc
    _snapshot = _Snapshot(_ACCOUNTS_FILE, stamp, {account["username"]: account for account in accounts})
    return _snapshot.accounts


def _save_accounts(accounts: list) -> None:
    global _snapshot
    for account in accounts:
        if not account.get("user_id"):
            account["user_id"] = secrets.token_hex(16)
        account.setdefault("auth_version", 1)
    for attempt in range(ACCOUNT_FILE_RETRIES):
        try:
            with caller_retries():
                atomic_write_json(_ACCOUNTS_FILE, accounts)
            break
        except PermissionError:
            if attempt == ACCOUNT_FILE_RETRIES - 1:
                raise
            time.sleep(ACCOUNT_FILE_RETRY_SECONDS)
    _snapshot = None


class Permit:
    """授權一次變更的登入或短效憑證；提交的當下還要再確認一次。"""

    identity: Identity

    def check(self) -> None:
        """授權已經失效時拋出例外。呼叫時持有 revocations。"""
        raise NotImplementedError

    def used(self) -> None:
        """寫入成功之後：只能使用一次的憑證在這裡作廢。"""


class SessionPermit(Permit):
    """已登入的操作者。登出只刪除這個登入，不影響同一帳號的其他裝置，所以要核對登入本身，不能只看帳號版本。"""

    def __init__(self, token: Optional[str]) -> None:
        self.token = token
        self.identity = session_identity(token)

    def check(self) -> None:
        if session_identity(self.token) != self.identity:
            raise SessionRevokedError("登入已失效，請重新登入")


def commit(permit: Optional[Permit], write: Callable[[], Any], then: Callable[[], Any] = lambda: None) -> Any:
    """提交點：確認授權、寫入、作廢憑證與後續動作（例如建立登入）一次完成，中間不會被撤銷插隊。

    會等待寫入，不可在事件迴圈中直接呼叫。回傳 then() 的結果；寫入失敗時憑證仍可再用。
    """
    with revocations:
        if permit:
            permit.check()
        write()
        if permit:
            permit.used()
        return then()


class AccountEdit:
    """持有帳號鎖期間的帳號資料；save() 之後才寫回檔案。"""

    def __init__(self, accounts: list, permit: Optional[Permit] = None) -> None:
        self.accounts = accounts
        self._permit = permit

    def find(self, username: str) -> Optional[dict]:
        return next((account for account in self.accounts if account["username"] == username), None)

    def current(self, identity: Identity) -> dict:
        """identity 對應的帳號；驗證之後帳號改變過就拒絕。"""
        account = self.find(identity.username)
        if account is None or identity_of(account) != identity:
            raise SessionRevokedError("登入已失效，請重新登入")
        return account

    def commit(self, write: Callable[[], Any], then: Callable[[], Any] = lambda: None) -> Any:
        return commit(self._permit, write, then)

    def save(self, then: Callable[[], Any] = lambda: None) -> Any:
        return self.commit(lambda: _save_accounts(self.accounts), then)


@contextlib.contextmanager
def edit_accounts(permit: Optional[Permit] = None) -> Iterator[AccountEdit]:
    """改帳號的唯一入口：在跨程序鎖內重新讀取，save() 時再確認授權仍然有效。會等待，不可在事件迴圈中呼叫。

    由網頁發起的變更一定要帶 permit；只有伺服器指令與啟動時的整理不帶。
    """
    with account_lock.hold():
        edit = AccountEdit(_load_accounts(), permit)
        if permit is not None:
            with revocations:
                permit.check()  # 等待鎖的期間已經失效：不必再核對驗證碼
            edit.current(permit.identity)
        yield edit


def identity_of(account: dict) -> Identity:
    return Identity(account["username"], account.get("user_id", ""), account.get("auth_version", 1))


def bump_version(account: dict) -> None:
    account["auth_version"] = account.get("auth_version", 1) + 1


def find_account(username: str) -> Optional[dict]:
    """目前的帳號資料，只供讀取。"""
    return current_accounts().get(username)


def is_current(identity: Identity) -> bool:
    account = find_account(identity.username)
    return account is not None and bool(identity.user_id) and identity_of(account) == identity


def _assign_missing_ids() -> None:
    if all(account.get("user_id") and "auth_version" in account for account in _load_accounts()):
        return
    with edit_accounts() as edit:
        edit.save()


def merge_restored_accounts(current: list, restored: list) -> list:
    """還原備份時決定每個帳號的 MFA：舊備份不能關閉現有的 MFA，也不能讓用過的復原碼重新生效。

    密碼使用備份的版本；auth_version 一律比目前與備份都大，還原前的登入全部失效。
    """
    by_id = {account["user_id"]: account for account in current if account.get("user_id")}
    by_name = {account["username"]: account for account in current}
    merged = []
    for backup in restored:
        account = dict(backup)
        if account.get("user_id"):
            kept = by_id.get(account["user_id"])
            same_name = by_name.get(account["username"])
            if kept is None and account["username"] == SUPER_ADMIN_USERNAME and same_name and same_name.get("mfa"):
                kept = same_name  # 換過主機等情況，admin 的編號不同：保留目前已開啟的 MFA
        else:
            kept = by_name.get(account["username"])  # 還沒有 user_id 的舊備份
        if kept is not None and kept.get("user_id"):
            account["user_id"] = kept["user_id"]
            for field in ("mfa", "mfa_changed"):
                account.pop(field, None)
                if kept.get(field) is not None:
                    account[field] = kept[field]
        known = [account.get("auth_version", 1)] + [
            other.get("auth_version", 1) for other in (kept, by_name.get(account["username"])) if other
        ]
        account["auth_version"] = max(known) + 1
        merged.append(account)
    return merged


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

    with edit_accounts() as edit:
        if edit.accounts != accounts:
            return  # 等待鎖的期間，帳號已由其他程序建立或修改
        admin = edit.find(SUPER_ADMIN_USERNAME)
        if admin is None:
            admin = {"username": SUPER_ADMIN_USERNAME}
            edit.accounts.append(admin)
        admin.update(new_password_fields(password))
        bump_version(admin)
        edit.save()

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


def authenticate(username: str, password: str, scope: str = "") -> Optional[Identity]:
    """驗證帳密，回傳驗證當時的帳號與版本；scope 決定失敗次數記在哪個來源（見 _attempt_key）。"""
    if _is_locked_out(username, scope):
        return None
    account = next((acc for acc in _load_accounts() if acc["username"] == username), None)
    if account is None:
        # 帳號不存在也跑一次 PBKDF2，避免以回應時間判斷帳號是否存在
        _hash_password_pbkdf2(password, _DUMMY_SALT)
        _record_failed_login(username, scope)
        return None
    if not _verify_password(password, account):
        _record_failed_login(username, scope)
        return None
    _clear_failed_logins(username, scope)
    if account.get("algo", "sha256") == "sha256" or not account.get("user_id"):
        account = _upgrade_account(account, password)
    return identity_of(account) if account else None


def verify_credentials(username: str, password: str, scope: str = "") -> bool:
    return authenticate(username, password, scope) is not None


def is_account_locked(username: str, scope: str = "") -> bool:
    return _is_locked_out(username, scope)


# ── Session 管理 ─────────────────────────────────────────────

def create_session(identity: "Identity | str", replaces: Optional[str] = None) -> str:
    """以通過驗證當時的帳號版本建立登入；驗證後版本已改變時，這個登入第一次使用就會被拒絕。

    replaces：換來這個登入的舊登入或登入憑證。瀏覽器還沒收到新 Cookie 就登出或取消時，帶來的是舊的，
    新的登入要一起刪除，否則登出後又變成已登入。
    """
    if isinstance(identity, str):
        account = find_account(identity)
        if account is None:
            raise ValueError("帳號不存在")
        identity = identity_of(account)
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    _sessions[token] = {"username": identity.username, "identity": identity, "created_at": now, "last_seen_at": now}
    if replaces:
        _sessions[token]["replaces"] = replaces
    return token


def validate_session(token: Optional[str], *, touch: bool = True) -> Optional[str]:
    sess = _sessions.get(token) if token else None
    if sess is None:
        return None
    now = datetime.now()
    last_seen_at = sess.get("last_seen_at", sess["created_at"])
    if (
        now - sess["created_at"] >= timedelta(hours=SESSION_MAX_TTL_HOURS)
        or now - last_seen_at >= timedelta(hours=SESSION_IDLE_TTL_HOURS)
        or not is_current(sess["identity"])
    ):
        _sessions.pop(token, None)
        return None
    sess.pop("replaces", None)  # 瀏覽器已經改用這個登入
    if touch:
        sess["last_seen_at"] = now
    return sess["username"]


def signed_in_user(token: Optional[str]) -> Optional[str]:
    """給背景檢查與操作紀錄使用：不延長登入，帳號資料讀不到時視為沒有登入。"""
    try:
        return validate_session(token, touch=False)
    except AccountsUnavailableError:
        return None


def session_identity(token: Optional[str]) -> Identity:
    """目前登入的帳號與版本。"""
    session = _sessions.get(token) if validate_session(token, touch=False) else None
    if session is None:
        raise SessionRevokedError("登入已失效，請重新登入")
    return session["identity"]


def session_remaining_seconds(token: Optional[str]) -> float:
    if not validate_session(token, touch=False):
        return 0.0
    sess = _sessions.get(token)
    if sess is None:
        return 0.0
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
    """撤銷一個登入，以及由它換來、瀏覽器還沒收到的登入。正在提交的變更會先完成，所以會等待。"""
    with revocations:
        _sessions.pop(token, None)
        for new_token, session in list(_sessions.items()):
            if session.get("replaces") == token:
                _sessions.pop(new_token, None)


def destroy_user_sessions(username: str) -> None:
    with revocations:
        for token, session in list(_sessions.items()):
            if session["username"] == username:
                _sessions.pop(token, None)


def expire_sessions() -> list[str]:
    """移除閒置或超過最長壽命的 Session，並回傳已移除的 token。"""
    now = datetime.now()
    idle_cutoff = now - timedelta(hours=SESSION_IDLE_TTL_HOURS)
    max_cutoff = now - timedelta(hours=SESSION_MAX_TTL_HOURS)
    expired = [
        token for token, session in list(_sessions.items())
        if session["created_at"] <= max_cutoff
        or session.get("last_seen_at", session["created_at"]) <= idle_cutoff
    ]
    for t in expired:
        _sessions.pop(t, None)
    return expired


def cleanup_expired_sessions() -> int:
    """清理過期 session，回傳清除數量。"""
    return len(expire_sessions())


# ── 帳號 CRUD ────────────────────────────────────────────────

def get_accounts() -> list[str]:
    return [a["username"] for a in _load_accounts()]


def add_account(username: str, password: str, permit: Optional[Permit] = None) -> tuple[bool, str]:
    if not ACCOUNT_NAME_PATTERN.fullmatch(username):
        return False, "帳號名稱需要 2 到 32 個字，只能使用中文、英文、數字、底線（_）、連字號（-）與點（.）"
    if problem := new_password_problem(password):
        return False, problem
    fields = new_password_fields(password)
    with edit_accounts(permit) as edit:
        if edit.find(username):
            return False, "帳號已存在"
        edit.accounts.append({"username": username, **fields})
        edit.save()
    return True, "帳號新增成功"


def delete_account(username: str, permit: Optional[Permit] = None) -> tuple[bool, str]:
    if username == SUPER_ADMIN_USERNAME:
        return False, "無法刪除最高管理者帳號"
    with edit_accounts(permit) as edit:
        if len(edit.accounts) <= 1:
            return False, "至少需保留一組帳號"
        account = edit.find(username)
        if account is None:
            return False, "帳號不存在"
        edit.accounts.remove(account)
        edit.save(lambda: destroy_user_sessions(username))
    return True, "帳號已刪除"


def new_password_problem(password: str) -> Optional[str]:
    if len(password) < ACCOUNT_PASSWORD_MIN_LENGTH:
        return f"密碼至少需要 {ACCOUNT_PASSWORD_MIN_LENGTH} 個字元"
    if len(password) > ACCOUNT_PASSWORD_MAX_LENGTH:
        return f"密碼最多 {ACCOUNT_PASSWORD_MAX_LENGTH} 個字元"
    return None


def change_password(username: str, new_password: str, permit: Optional[Permit] = None) -> tuple[bool, str]:
    if problem := new_password_problem(new_password):
        return False, problem
    fields = new_password_fields(new_password)
    with edit_accounts(permit) as edit:
        account = edit.find(username)
        if account is None:
            return False, "帳號不存在"
        account.update(fields)
        bump_version(account)
        edit.save(lambda: destroy_user_sessions(username))
    if username == SUPER_ADMIN_USERNAME:
        _remove_initial_password_file()
    return True, "密碼已更新"
