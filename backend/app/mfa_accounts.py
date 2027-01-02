"""帳號的兩步驟驗證：核對驗證碼與復原碼、開啟、更換、關閉、重設，以及 admin 的設定授權碼。

這裡的函式會等待檔案鎖或計算雜湊，不可在事件迴圈中直接呼叫。每一項變更都在帳號鎖內重新讀取帳號、
確認版本沒有改變，寫入磁碟之後才算成功。

permit 是授權這次變更的登入或登入憑證，寫入的當下會再確認一次；網頁一定要帶，伺服器指令沒有登入所以不帶。
then 在寫入成功後、別人能撤銷之前執行（例如建立登入），它的結果就是回傳值。
"""

import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from app import auth, config, master_key, mfa_codes, mfa_limits, mfa_tickets, private_dir, storage_lock
from app.mfa_tickets import MfaError

logger = logging.getLogger(__name__)

_SETUP_CODE_LABEL = "設定授權碼"
RESTORE_UNFINISHED = "上次還原還沒有處理完。請先啟動一次服務，讓它回到完整的資料，再執行這個指令"


def _nothing() -> None:
    return None


def _wrong(message: str = "驗證碼錯誤") -> MfaError:
    return MfaError("wrong_code", message)


def _paused() -> MfaError:
    return MfaError("paused", "錯誤次數過多，請稍後再試", 429)


def _unavailable(exc: Exception) -> MfaError:
    logger.error("✗ 無法核對驗證碼：%s", exc)
    return MfaError("totp_unavailable", "驗證碼功能暫時停用，請使用復原碼；原因請看系統日誌", 503)


def _enabled(account: dict) -> dict:
    mfa = account.get("mfa")
    if not mfa:
        raise MfaError("not_enabled", "這個帳號沒有開啟兩步驟驗證", 409)
    return mfa


def _changed(account: dict, by: str) -> None:
    """記下最後一次變更：伺服器指令不經過網站，要靠這個欄位才看得到。"""
    account["mfa_changed"] = {"at": int(time.time()), "by": by}
    auth.bump_version(account)


def is_enabled(username: str) -> bool:
    account = auth.find_account(username)
    return bool(account and account.get("mfa"))


def recovery_codes_left(username: str) -> int:
    account = auth.find_account(username) or {}
    return sum(1 for record in (account.get("mfa") or {}).get("recovery", []) if not record.get("used_at"))


# ── 驗證碼 ──────────────────────────────────────────────────

def verify_totp(
    identity: auth.Identity, text: str, source: str,
    permit: Optional[auth.Permit] = None, then: Callable[[], Any] = _nothing,
) -> Any:
    """核對並用掉一組驗證碼。檢查、比較與寫入在同一個鎖內，同時送出相同驗證碼只有一個成功。"""
    code = mfa_codes.normalize_totp(text)
    if mfa_limits.paused(mfa_limits.TOTP, identity.user_id, source):
        raise _paused()
    if code is None:
        mfa_limits.record_failure(mfa_limits.TOTP, identity.user_id, source, identity.username)
        raise _wrong()
    with auth.edit_accounts(permit) as edit:
        mfa = _enabled(edit.current(identity))
        # 等待鎖的期間，前面的請求可能已經用完次數
        if mfa_limits.paused(mfa_limits.TOTP, identity.user_id, source):
            raise _paused()
        try:
            secret = master_key.decrypt(mfa["secret"], identity.user_id)
        except master_key.MasterKeyError as exc:
            raise _unavailable(exc) from exc
        now = time.time()
        step = mfa_codes.matching_step(secret, code, now)
        if step is None or step <= mfa["last_step"]:
            mfa_limits.record_failure(mfa_limits.TOTP, identity.user_id, source, identity.username)
            if mfa["last_step"] > mfa_codes.time_step(now) + 1:
                mfa_limits.add_alert("clock", identity.username)
                raise MfaError("clock", "主機時間可能不正確，請用復原碼登入，並檢查主機時間")
            if step is not None:
                raise MfaError("used_code", "這組驗證碼已經使用過，請等待驗證器產生新的驗證碼")
            raise _wrong()
        mfa["last_step"] = step
        result = edit.save(then)  # 寫入失敗會拋出例外，這次驗證不算成功
    mfa_limits.record_success(mfa_limits.TOTP, identity.user_id, source)
    return result


# ── 復原碼 ──────────────────────────────────────────────────

def check_recovery_attempt(identity: auth.Identity, text: str, source: str) -> str:
    """計算雜湊前的檢查：次數、格式。回傳整理過的復原碼。"""
    if mfa_limits.paused(mfa_limits.RECOVERY, identity.user_id, source):
        raise _paused()
    code = mfa_codes.normalize_code(text, config.MFA_RECOVERY_CODE_LENGTH)
    if code is None:
        mfa_limits.record_failure(mfa_limits.RECOVERY, identity.user_id, source, identity.username)
        raise _wrong("復原碼錯誤")
    return code


def use_recovery_code(
    identity: auth.Identity, text: str, source: str,
    permit: Optional[auth.Permit] = None, then: Callable[[], Any] = _nothing,
) -> Any:
    """核對並用掉一組復原碼。雜湊在鎖外計算，進入鎖後再確認這一組沒有被用掉或換掉。"""
    code = check_recovery_attempt(identity, text, source)  # 排隊期間次數可能已經用完
    if not auth.is_current(identity):
        raise auth.SessionRevokedError("登入已失效，請重新登入")
    records = _enabled(auth.find_account(identity.username) or {})["recovery"]
    index = mfa_codes.matching_index(code, records)
    with auth.edit_accounts(permit) as edit:
        current = _enabled(edit.current(identity))["recovery"]
        if index is None or index >= len(current) or current[index] != records[index] or current[index].get("used_at"):
            mfa_limits.record_failure(mfa_limits.RECOVERY, identity.user_id, source, identity.username)
            raise _wrong("復原碼錯誤或已經使用過")
        current[index]["used_at"] = int(time.time())
        result = edit.save(then)
    mfa_limits.record_success(mfa_limits.RECOVERY, identity.user_id, source)
    logger.warning("⚠ %s 使用了一組復原碼，還剩 %d 組", identity.username, sum(1 for r in current if not r.get("used_at")))
    return result


def _new_recovery_set() -> Tuple[List[str], List[Dict[str, Any]]]:
    codes = mfa_codes.new_recovery_codes()
    return [mfa_codes.display_code(code) for code in codes], [mfa_codes.hash_code(code) for code in codes]


def regenerate_recovery_codes(identity: auth.Identity, permit: Optional[auth.Permit] = None) -> List[str]:
    codes, records = _new_recovery_set()
    with auth.edit_accounts(permit) as edit:
        _enabled(edit.current(identity))["recovery"] = records
        edit.save()
    return codes


# ── 開啟、更換、關閉、重設 ───────────────────────────────────

def enable(
    identity: auth.Identity, secret: bytes, text: str,
    permit: "Optional[mfa_tickets.LoginPermit | mfa_tickets.EnrollmentPermit]" = None,
) -> Tuple[Optional[str], List[str]]:
    """以新手機的驗證碼確認後開啟或更換；回傳換來的新登入（沒有 permit 時為 None）與新的復原碼。

    這個帳號的所有登入都會失效；完成設定的瀏覽器剛通過密碼與新手機驗證，換成新的登入。
    """
    code = mfa_codes.normalize_totp(text)
    # 先確認驗證碼再產生復原碼：十組雜湊約一秒，不能讓打錯字也付出這個代價
    if code is None or mfa_codes.matching_step(secret, code, time.time()) is None:
        raise _wrong()
    codes, records = _new_recovery_set()
    with auth.edit_accounts(permit) as edit:
        account = edit.current(identity)
        if isinstance(permit, mfa_tickets.LoginPermit) and _setup_code_exists(identity):
            # 取得這張設定憑證後，主機上又產生了新的授權碼：以新的為準
            mfa_tickets.drop_setups(identity)
            raise MfaError("expired", "主機上已產生新的設定授權碼，請重新登入並輸入新的授權碼", 401)
        step = mfa_codes.matching_step(secret, code, time.time())
        if step is None:
            raise _wrong("驗證碼已經過期，請輸入新的驗證碼")
        try:
            box = master_key.encrypt(secret, identity.user_id)
        except master_key.MasterKeyError as exc:
            raise _unavailable(exc) from exc
        account["mfa"] = {
            "secret": box, "last_step": step, "recovery": records, "enabled_at": int(time.time()),
        }
        _changed(account, "self")

        def sign_in_again() -> Optional[str]:
            auth.destroy_user_sessions(identity.username)
            return auth.create_session(auth.identity_of(account), replaces=permit.token) if permit else None

        return edit.save(sign_in_again), codes


def disable(identity: auth.Identity, permit: Optional[auth.Permit] = None) -> None:
    if identity.username == config.SUPER_ADMIN_USERNAME:
        raise MfaError("required", "admin 必須使用兩步驟驗證，只能更換手機")
    with auth.edit_accounts(permit) as edit:
        account = edit.current(identity)
        _enabled(account)
        account["mfa"] = None
        _changed(account, "self")
        edit.save(lambda: auth.destroy_user_sessions(identity.username))


def reset(username: str, permit: auth.Permit) -> None:
    """admin 在後台替子帳號重設。"""
    if permit.identity.username != config.SUPER_ADMIN_USERNAME or username == config.SUPER_ADMIN_USERNAME:
        raise MfaError("forbidden", "只有 admin 可以重設子帳號的兩步驟驗證")
    with auth.edit_accounts(permit) as edit:
        account = edit.find(username)
        if account is None:
            raise MfaError("no_account", "帳號不存在", 404)
        _enabled(account)
        account["mfa"] = None
        _changed(account, "admin")
        edit.save(lambda: auth.destroy_user_sessions(username))


# ── 設定授權碼：證明 admin 能在主機上執行指令 ─────────────────

def _write_setup_code(account: dict) -> str:
    """必須持有帳號鎖；新的授權碼會取代舊的。"""
    code = mfa_codes.new_code(config.MFA_SETUP_CODE_LENGTH)
    now = int(time.time())  # 只讀一次：分開讀取而跨過整秒時，期限會多 1 秒，授權碼一產生就無效
    private_dir.replace_file(config.MFA_SETUP_CODE_FILE_NAME, json.dumps({
        "user_id": account["user_id"], "auth_version": account["auth_version"],
        "created_at": now, "expires_at": now + config.MFA_SETUP_SECONDS,
        "failures": 0, "code": mfa_codes.hash_code(code),
    }).encode("ascii"), _SETUP_CODE_LABEL)
    return mfa_codes.display_code(code)


def create_setup_code() -> str:
    """只供伺服器指令使用；網頁與 API 沒有任何方法可以產生授權碼。"""
    with auth.edit_accounts() as edit:
        admin = edit.find(config.SUPER_ADMIN_USERNAME)
        if admin is None:
            raise MfaError("no_account", "找不到 admin 帳號，請先啟動一次服務", 404)
        if admin.get("mfa"):
            raise MfaError("already_enabled", "admin 已經開啟兩步驟驗證。手機與復原碼都遺失時，請改用 reset-mfa admin", 409)
        if not admin.get("user_id"):
            edit.save()
        return _write_setup_code(admin)


def reset_from_server(username: str) -> Optional[str]:
    """只供伺服器指令使用：清除 MFA 並讓所有登入失效；admin 會同時得到新的設定授權碼。"""
    with auth.edit_accounts() as edit:
        if storage_lock.restore_unfinished(config.STORAGE_DIR):  # 之後退回還原前，會蓋掉這次修改
            raise MfaError("restore_unfinished", RESTORE_UNFINISHED, 409)
        account = edit.find(username)
        if account is None:
            raise MfaError("no_account", f"找不到帳號 {username}", 404)
        account["mfa"] = None
        _changed(account, "server")
        edit.save()
        return _write_setup_code(account) if username == config.SUPER_ADMIN_USERNAME else None


def delete_setup_code() -> None:
    """必須持有帳號鎖。"""
    private_dir.delete_file(config.MFA_SETUP_CODE_FILE_NAME)


def _read_setup_code(identity: auth.Identity) -> Dict[str, Any]:
    raw = private_dir.read_file(config.MFA_SETUP_CODE_FILE_NAME, _SETUP_CODE_LABEL)
    try:
        data = json.loads(raw) if raw else {}
        now = time.time()
        if (
            (data["user_id"], data["auth_version"]) == (identity.user_id, identity.auth_version)
            and data["created_at"] <= now < data["expires_at"]
            and data["expires_at"] - data["created_at"] <= config.MFA_SETUP_SECONDS
            and 0 <= data["failures"] < config.MFA_SETUP_CODE_TOTAL_LIMIT
            and mfa_codes.valid_hash_record(data["code"])
        ):
            return data
    except (ValueError, KeyError, TypeError):
        pass
    raise MfaError("no_setup_code", "沒有有效的設定授權碼，請在主機上重新產生")


def _setup_code_exists(identity: auth.Identity) -> bool:
    try:
        return bool(_read_setup_code(identity))
    except MfaError:
        return False


def check_setup_attempt(identity: auth.Identity, text: str, source: str) -> str:
    if mfa_limits.paused(mfa_limits.SETUP_CODE, identity.user_id, source):
        raise _paused()
    code = mfa_codes.normalize_code(text, config.MFA_SETUP_CODE_LENGTH)
    if code is None:
        mfa_limits.record_failure(mfa_limits.SETUP_CODE, identity.user_id, source, identity.username)
        raise _wrong("設定授權碼錯誤")
    return code


def use_setup_code(
    identity: auth.Identity, text: str, source: str,
    permit: Optional[auth.Permit] = None, then: Callable[[], Any] = _nothing,
) -> Any:
    """核對並作廢設定授權碼；同時使用同一組只有一個成功。"""
    code = check_setup_attempt(identity, text, source)
    record = _read_setup_code(identity)["code"]
    matched = mfa_codes.matches(code, record)
    with auth.edit_accounts(permit) as edit:
        if edit.current(identity).get("mfa"):
            raise MfaError("already_enabled", "admin 已經開啟兩步驟驗證，請重新登入", 409)
        data = _read_setup_code(identity)
        mfa_tickets.drop_setups(identity)  # 這組授權碼比已經發出的設定憑證新
        if matched and data["code"] == record:
            result = edit.commit(delete_setup_code, then)
        else:
            mfa_limits.record_failure(mfa_limits.SETUP_CODE, identity.user_id, source, identity.username)
            data["failures"] += 1
            if data["failures"] >= config.MFA_SETUP_CODE_TOTAL_LIMIT:
                delete_setup_code()
                logger.warning("⚠ 設定授權碼輸錯 %d 次，已經作廢", data["failures"])
            else:
                private_dir.replace_file(
                    config.MFA_SETUP_CODE_FILE_NAME, json.dumps(data).encode("ascii"), _SETUP_CODE_LABEL,
                )
            raise _wrong("設定授權碼錯誤")
    mfa_limits.record_success(mfa_limits.SETUP_CODE, identity.user_id, source)
    return result


# ── 給後台與背景工作的狀態 ───────────────────────────────────

_reported_server_changes: Optional[Dict[str, int]] = None


def report_server_changes() -> None:
    """伺服器指令改過 MFA 時寫進系統日誌與總覽；由背景工作定期呼叫。"""
    global _reported_server_changes
    changes = {
        name: account["mfa_changed"]["at"] for name, account in auth.current_accounts().items()
        if (account.get("mfa_changed") or {}).get("by") == "server"
    }
    previous, _reported_server_changes = _reported_server_changes, changes
    if previous is None:
        return  # 服務啟動前就有的變更
    for name, changed_at in changes.items():
        if previous.get(name) != changed_at:
            mfa_limits.add_alert("server_reset", name)
            logger.warning("⚠ 已在伺服器上以指令重設 %s 的兩步驟驗證，這個帳號的登入全部失效", name)


def decryption_problem() -> Optional[str]:
    failed = []
    for name, account in auth.current_accounts().items():
        if account.get("mfa"):
            try:
                master_key.decrypt(account["mfa"]["secret"], account["user_id"])
            except master_key.MasterKeyError as exc:
                failed.append(f"{name}（{exc}）")
    return "、".join(failed) or None


def storage_problem() -> Optional[str]:
    """受保護資料夾不能使用時，帳號鎖也不可信任：停止所有後台登入與帳號變更。"""
    return private_dir.problem()


def key_problem() -> Optional[str]:
    return master_key.problem()
