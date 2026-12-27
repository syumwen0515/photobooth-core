"""在伺服器上查看或重設後台「系統參數」（不需開啟後台）。

主要用途：IP 白名單或信任網址設錯、被擋在後台外時，透過 SSH 在伺服器上執行：

    python -m app.settings_cli reset-access

設定檔損壞、無效或遺失，後台要求修復時：

    python -m app.settings_cli repair

ngrok Traffic Policy 寫錯、經 ngrok 連不進後台時：

    python -m app.settings_cli clear-ngrok-policy

admin 第一次設定兩步驟驗證，或手機與復原碼都遺失時：

    python -m app.settings_cli mfa-setup-code
    python -m app.settings_cli reset-mfa 帳號名稱
    python -m app.settings_cli mfa-check

（clear-ngrok-policy 清除後需重新啟動 ngrok 才會生效：經 ssh -L 通道進後台按停止／啟動，或重新啟動服務。）

執行中的服務會在幾秒內自動套用，不需要重新啟動。請以執行服務的同一個帳號執行，
避免設定檔的擁有者改變。有設定對應環境變數的項目以環境變數為準，這裡無法修改。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Iterator

from app import (
    account_lock, auth, config, master_key, mfa_accounts, ngrok_policy, private_dir, settings_record, storage_lock,
)
from app.config import NGROK_TRAFFIC_POLICY_FILE, SYSTEM_ACCESS_SETTING_KEYS, SYSTEM_SETTING_SPECS, SYSTEM_SETTINGS_FILE
from app.runtime_settings import RuntimeSettings, SettingsValidationError


@contextlib.contextmanager
def _write_lock() -> Iterator[None]:
    """還原替換 storage 期間不可寫入設定，否則會寫進正要換掉的資料夾，或擋住新的資料夾就位。

    受保護資料夾有問題時照常執行：這些指令是被擋在後台外時的救援方式。
    """
    with account_lock.hold_if_usable():
        if storage_lock.restore_unfinished(config.STORAGE_DIR):
            raise account_lock.AccountLockError(mfa_accounts.RESTORE_UNFINISHED)
        yield


def _settings() -> RuntimeSettings:
    return RuntimeSettings(SYSTEM_SETTING_SPECS, SYSTEM_SETTINGS_FILE, record=settings_record)


def _repair(settings: RuntimeSettings, drop: list[str]) -> None:
    """設定檔不能採用時重新寫入，並列出無法得知原本內容的項目；不會默默改成預設值。"""
    print(f"{settings.problem_text()}，已" + ("以上次確認過的設定重新寫入。" if settings.problem.certain else "重新寫入仍然有效的項目。"))
    if unknown := settings.repair(drop):
        print("以下項目找不到原本的設定，現在是預設值，請到後台重新確認：")
        for key in unknown:
            print(f"  {key} = {json.dumps(settings.get(key), ensure_ascii=False)}")


def _show(settings: RuntimeSettings) -> None:
    if settings.problem is not None:
        print(f"注意：{settings.problem_text()}；以下是" + ("上次確認過的設定。" if settings.problem.certain else "仍然有效的項目與預設值。")
              + "執行 repair 可以重新寫入。")
    for item in settings.describe():
        source = "環境變數" if item["env_locked"] else ("後台設定" if item["customized"] else "預設")
        print(f"{item['key']} = {json.dumps(item['value'], ensure_ascii=False)}  [{source}: {item['env']}]")


def _reset(settings: RuntimeSettings, keys: list[str]) -> int:
    known = {item["key"] for item in settings.describe()}
    unknown = [key for key in keys if key not in known]
    if unknown:
        print(f"未知的設定：{', '.join(unknown)}", file=sys.stderr)
        return 2
    locked = [key for key in keys if settings.env_locked(key)]
    for key in locked:
        print(f"略過 {key}：由環境變數設定，請修改環境變數後重新啟動服務", file=sys.stderr)
    targets = [key for key in keys if key not in locked]
    if not targets:
        return 1 if locked else 0
    if settings.problem is not None and set(SYSTEM_ACCESS_SETTING_KEYS) <= set(keys):
        _repair(settings, targets)  # reset-access 是被擋在後台外時的救援，設定檔有問題時也要能用
    try:
        changed = settings.update({key: None for key in targets})
    except SettingsValidationError as exc:
        print(f"失敗：{exc}", file=sys.stderr)
        return 1
    for key in targets:
        print(f"{key} 已恢復預設：{json.dumps(settings.get(key), ensure_ascii=False)}"
              + ("" if key in changed else "（原本就是預設）"))
    print("執行中的服務會在幾秒內自動套用。")
    return 1 if locked else 0


# ── 兩步驟驗證 ───────────────────────────────────────────────

def _wrong_user(target: Path) -> str | None:
    """以別的帳號（常見是 root）寫入會讓服務之後讀不到檔案：不執行，並說明該用哪個帳號。"""
    if os.name == "nt" or not target.exists() or target.stat().st_uid == os.geteuid():
        return None
    import pwd
    uid = target.stat().st_uid
    try:
        owner = pwd.getpwuid(uid).pw_name
    except KeyError:
        owner = f"#{uid}"
    return f"{target} 屬於 {owner}，請改用同一個帳號執行：sudo -u '{owner}' {sys.executable} -m app.settings_cli …"


def _accounts_problem() -> str | None:
    if problem := _wrong_user(config.ACCOUNTS_FILE) or _wrong_user(private_dir.path()):
        return problem
    if not config.ACCOUNTS_FILE.exists():
        return f"找不到帳號資料 {config.ACCOUNTS_FILE}，請確認環境變數與服務相同，並先啟動一次新版服務"
    return None


def _print_setup_code(code: str) -> None:
    print(f"設定授權碼：{code}")
    print(f"{config.MFA_SETUP_SECONDS // 60} 分鐘內有效，只能使用一次。")
    print("請開啟後台登入頁，輸入 admin 的密碼，再輸入這組授權碼。")


def _mfa_check() -> int:
    """只檢查，不建立也不修改任何檔案；全部正常才回傳 0。"""
    accounts_error, admin = None, None
    try:
        auth.use_file(config.ACCOUNTS_FILE)
        admin = auth.find_account(config.SUPER_ADMIN_USERNAME)
    except auth.AccountsUnavailableError as exc:
        accounts_error = str(exc)
    wrong_user = _wrong_user(config.ACCOUNTS_FILE) or _wrong_user(private_dir.path())
    checks = (
        ("執行指令的帳號與服務相同", wrong_user),
        ("受保護資料夾", private_dir.problem()),
        ("主金鑰", master_key.problem()),
        ("帳號資料", accounts_error),
        ("驗證器金鑰可以解密", None if accounts_error else mfa_accounts.decryption_problem()),
    )
    print(f"受保護資料夾：{private_dir.path()}")
    print(f"帳號資料：{config.ACCOUNTS_FILE}")
    for name, problem in checks:
        print(f"[正常] {name}" if problem is None else f"[有問題] {name}：{problem}")
    if admin is not None:
        print("admin 兩步驟驗證：" + ("已開啟" if admin.get("mfa") else "尚未設定，下次登入時需要設定授權碼"))
    return 1 if any(problem for _, problem in checks) else 0


def _mfa_command(command: str, username: str | None) -> int:
    if command == "mfa-check":
        return _mfa_check()
    if problem := _accounts_problem():
        print(f"沒有執行：{problem}", file=sys.stderr)
        return 1
    auth.use_file(config.ACCOUNTS_FILE)
    try:
        if command == "mfa-setup-code":
            _print_setup_code(mfa_accounts.create_setup_code())
            return 0
        code = mfa_accounts.reset_from_server(username)
    except (
        mfa_accounts.MfaError, auth.AccountsUnavailableError, account_lock.AccountLockError, private_dir.PrivateDirError,
    ) as exc:
        print(f"沒有執行：{exc}", file=sys.stderr)
        return 1
    print(f"已重設 {username} 的兩步驟驗證，這個帳號的登入會在幾秒內全部失效。密碼沒有改變。")
    if code:
        _print_setup_code(code)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.settings_cli", description="查看或重設後台系統參數")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("show", help="列出所有系統參數與來源")
    sub.add_parser("reset-access", help="清除 IP 白名單、信任網址與 CORS（被擋在後台外時使用）")
    sub.add_parser("repair", help="設定檔損壞、無效或遺失時，以上次確認過的設定重新寫入；沒有時其餘項目恢復預設")
    sub.add_parser("clear-ngrok-policy", help="清除後台設定的 ngrok Traffic Policy（被 policy 擋在外面時使用）")
    reset = sub.add_parser("reset", help="把指定的參數恢復預設")
    reset.add_argument("keys", nargs="+", metavar="KEY")
    sub.add_parser("mfa-setup-code", help="產生 admin 首次設定兩步驟驗證需要的授權碼")
    reset_mfa = sub.add_parser("reset-mfa", help="清除帳號的兩步驟驗證並讓它的登入失效（手機與復原碼都遺失時使用）")
    reset_mfa.add_argument("username", metavar="帳號名稱")
    sub.add_parser("mfa-check", help="檢查主金鑰、資料夾權限與帳號資料（只檢查，不修改）")
    args = parser.parse_args(argv)
    if args.command in ("mfa-setup-code", "reset-mfa", "mfa-check"):
        return _mfa_command(args.command, getattr(args, "username", None))
    if args.command == "show":
        _show(_settings())
        return 0
    try:
        with _write_lock():
            return _change(args)
    except account_lock.AccountLockError as exc:
        print(f"沒有執行：{exc}", file=sys.stderr)
        return 1


def _change(args: argparse.Namespace) -> int:
    if args.command == "clear-ngrok-policy":
        if ngrok_policy.clear_policy(NGROK_TRAFFIC_POLICY_FILE):
            print("ngrok Traffic Policy 已清除。執行中的 ngrok 仍使用舊規則，請停止後重新啟動 ngrok（或重新啟動服務）。")
        else:
            print("目前沒有設定 ngrok Traffic Policy。")
        return 0
    if args.command == "repair":
        settings = _settings()
        if settings.problem is None:
            print("系統參數設定檔沒有問題，不需要修復。")
            return 0
        if settings.restricted and (problem := _wrong_user(private_dir.path())):  # 讀不到確認紀錄，會誤以為沒有
            print(f"沒有執行：{problem}", file=sys.stderr)
            return 1
        _repair(settings, [])
        print("執行中的服務會在幾秒內自動套用。")
        return 0
    keys = list(SYSTEM_ACCESS_SETTING_KEYS) if args.command == "reset-access" else args.keys
    return _reset(_settings(), keys)


if __name__ == "__main__":
    sys.exit(main())
