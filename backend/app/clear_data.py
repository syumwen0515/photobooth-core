"""清除這台主機上一場活動的資料（first_run_setup.bat 的最後一步）。必須先停止網站服務：

    python -m app.clear_data                顯示會清除與保留的內容，輸入 Y 才開始
    python -m app.clear_data --yes          不詢問（排程或 CI）；使用權與還原紀錄的檢查照常進行

從檢查到全部刪除完成，都在同一個程序裡持有 storage 使用權與帳號鎖；取不到、或無法確認時不刪除任何東西。
只刪除下面列出的項目，其他檔案保留並列出來。

刪除順序：對外通道的啟動授權 → 連線憑證 → 照片與網站內容 → 帳號 → 系統參數。中途失敗或被強制結束時，
留下的資料不會在沒有存取限制的情況下對外開放；再執行一次就會繼續清完。
"""

import argparse
import os
import stat
import sys
from pathlib import Path
from typing import Callable, List, Tuple

from app import (
    account_lock, auth, backup, config, leftover_process, mfa_accounts, persistence, pickup_access, private_dir, settings_record, storage_lock,
)

CLEARED, FAILED, CANCELLED = 0, 1, 3  # first_run_setup.bat 依結束代碼顯示結果

# (說明, 設定檔, 整個清空的資料夾)；新增 storage 裡的檔案時要加進來（tests 會比對 config）
_GROUPS: Tuple[Tuple[str, Tuple[Path, ...], Tuple[Path, ...]], ...] = (
    ("ngrok、Cloudflare Tunnel 與 LINE 的設定和憑證", (
        config.TUNNEL_STATE_LEGACY_FILE, config.NGROK_CONFIG_FILE, config.CLOUDFLARE_CONFIG_FILE, config.LINE_CONFIG_FILE,
        config.NGROK_TRAFFIC_POLICY_FILE,
    ), ()),
    ("所有照片、縮圖與取件碼", (config.PICKUP_ACCESS_FILE, config.GALLERY_HIDDEN_FILE, config.PHOTO_STATS_FILE), (config.INCOMING_DIR, config.THUMB_DIR)),
    ("首頁底圖、網站圖示、首頁文字、公告與相簿設定", (
        config.FAVICON_FILE, config.INDEX_TEXT_FILE, config.ANNOUNCEMENT_CONFIG_FILE, config.GALLERY_CONFIG_FILE,
    ), (config.BG_DIR,)),
    ("自拍設定、模板與自訂字型", (config.SELFIE_CONFIG_FILE, config.TEMPLATES_META_FILE, config.FONTS_META_FILE),
     (config.TEMPLATES_DIR, config.FONTS_DIR)),
    ("損壞後保留的設定檔", (), (config.STORAGE_DIR / persistence.DAMAGED_DIR_NAME,)),
    ("後台帳號（下次啟動時產生一次性密碼）", (config.ACCOUNTS_FILE,), ()),
    ("系統參數（存取限制、防護與日誌等級）", (config.SYSTEM_SETTINGS_FILE,), ()),
)


class ClearError(RuntimeError):
    """開始刪除之前就拒絕，資料沒有改變。"""


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _refuse_links() -> None:
    """連結指向別處時不跟著刪除。storage 本身可以是符號連結（deploy/README.md 2.3），由服務與這裡一起解析。"""
    for _, _, folders in _GROUPS:
        for folder in folders:
            if _is_link(folder):
                raise ClearError(f"{folder} 是連結，指向其他位置的資料。請先確認並移除連結")


def _accounts_need_it() -> bool:
    """帳號由有受保護資料夾的版本使用過。內容損壞的帳號檔不算：不能登入，正是需要清除重來的情況。"""
    try:
        return any(account.get("user_id") for account in auth.parse_accounts(config.ACCOUNTS_FILE.read_bytes()))
    except (FileNotFoundError, auth.AccountsUnavailableError):
        return False


def refuse_unusable_private_dir() -> None:
    """對外通道的啟動授權在受保護資料夾裡：讀不到就不能確定已經取消。"""
    if not private_dir.exists():
        if _accounts_need_it():
            raise ClearError(
                f"這份資料的帳號已經使用過，但找不到受保護資料夾 {private_dir.path()}。請確認指令與服務使用相同的 MFA_SECRETS_DIR；"
                "資料夾確實已遺失時，先啟動一次服務讓它重新建立，停止服務後再執行"
            )
    elif problem := private_dir.problem():
        raise ClearError(
            f"受保護資料夾有問題：{problem}。資料夾：{private_dir.path()}。請以執行服務的帳號執行；"
            "如果它是從另一台電腦複製來的，請先移到別處保存，不要刪除"
        )


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        if os.name != "nt" or _is_link(path):
            raise
        path.chmod(stat.S_IWRITE)  # Windows 不能刪除唯讀檔案，例如從記憶卡複製來的照片
        path.unlink(missing_ok=True)


def cancel_tunnel_approval() -> None:
    """服務停止時使用：結束留下的通道程序，並取消啟動授權，之後不會自動對外開放。"""
    if not leftover_process.end_all():  # 紀錄刪掉之後就找不到它了
        raise OSError(leftover_process.WARNING)
    config.TUNNEL_PROCESS_FILE.unlink(missing_ok=True)
    if private_dir.exists():
        private_dir.delete_file(config.TUNNEL_STATE_FILE_NAME)
    config.TUNNEL_REVOKED_FILE.unlink(missing_ok=True)  # 註明的是上面那份授權，已經沒有作用


def _delete_setup_code() -> None:
    if private_dir.exists():
        mfa_accounts.delete_setup_code()


def _delete_all() -> List[str]:
    """逐項刪除；其中一項失敗時仍繼續，回傳失敗的說明。"""
    failures: List[str] = []

    def attempt(name: str, step: Callable[[], object]) -> bool:
        try:
            step()
            return True
        except (OSError, private_dir.PrivateDirError) as exc:
            failures.append(f"{name}（{getattr(exc, 'strerror', None) or exc}）")
            return False

    attempt("對外通道的啟動授權", cancel_tunnel_approval)
    attempt("歷史取件碼紀錄", pickup_access.forget_everything)  # 刪除照片之前先記下，之後不會再發給別人
    for _, files, folders in _GROUPS:
        for folder in folders:
            found: List[Path] = []
            if folder.is_dir():
                attempt(folder.name, lambda folder=folder, found=found: found.extend(folder.iterdir()))
            for path in found:
                if _is_link(path) or not path.is_dir():
                    attempt(f"{folder.name}/{path.name}", lambda path=path: _unlink(path))
        for path in files:
            attempt(path.name, lambda path=path: _unlink(path))
    attempt(config.PHOTO_CODES_FILE.name, lambda: persistence.atomic_write_json(config.PHOTO_CODES_FILE, {}))
    attempt("尚未使用的設定授權碼", _delete_setup_code)
    if not config.SYSTEM_SETTINGS_FILE.exists():  # 還在的話，留著確認紀錄才不會放寬限制
        attempt("系統參數的確認紀錄", settings_record.clear)
    return failures


def _leftovers() -> List[str]:
    """不在清單上而保留的檔案與子資料夾。"""
    known = {config.PHOTO_CODES_FILE, *(path for _, files, _ in _GROUPS for path in files)}
    folders = {folder for _, _, group in _GROUPS for folder in group}
    found = [path for path in config.STORAGE_DIR.iterdir() if path not in known | folders]
    for folder in folders:
        found += folder.iterdir() if folder.is_dir() else ()
    return sorted(path.relative_to(config.STORAGE_DIR).as_posix() for path in found)


def _kept() -> List[str]:
    kept = [
        f"兩步驟驗證的主金鑰：{private_dir.path()}", f"日誌與操作紀錄：{config.LOG_DIR}",
        f"後台備份的工作資料夾：{config.BACKUP_WORK_DIR}（下次啟動服務時清空）", "你另外存放的備份檔與金鑰檔",
    ]
    previous = [entry["name"] for entry in backup.list_pre_restore_dirs(config.STORAGE_DIR)]
    if previous:
        kept.append(f"還原前保留的資料，裡面也有照片：{config.STORAGE_DIR.resolve().parent} 的 {'、'.join(previous)}。"
                    "確認不需要後請自行刪除")
    return kept


def clear(service_stopped: bool = False) -> List[str]:
    """清除全部資料，回傳刪不掉的項目。開始刪除之前的任何問題都拋出例外，資料不變。"""
    storage_lock.require_known_service(config.STORAGE_DIR, service_stopped, "清除資料")
    with storage_lock.hold(config.STORAGE_DIR, storage_lock.CLEAR):
        # 還原到一半時 storage 與暫存資料夾混在一起：先回到完整的狀態；不能處理就拒絕
        if notice := backup.recover_interrupted_restore(config.STORAGE_DIR):
            print(notice)
        refuse_unusable_private_dir()
        _refuse_links()
        with account_lock.hold_if_usable():  # 伺服器指令也會寫入 storage
            return _delete_all()


def _asks(question: str) -> bool:
    try:
        return input(f"{question} (Y/N) ").strip().upper() == "Y"
    except EOFError:
        return False


def _confirmed() -> bool:
    print(f"\n資料位置：{config.STORAGE_DIR.resolve()}\n\n會清除：")
    for text, _, _ in _GROUPS:
        print(f"  - {text}")
    print("會保留：")
    for text in _kept():
        print(f"  - {text}")
    return _asks("\n清除後無法復原。確定要清除嗎？")


def _old_service_stopped() -> bool:
    """舊版服務不會登記使用權，只能由人確認；不需要確認時回傳 True。"""
    try:
        storage_lock.require_known_service(config.STORAGE_DIR, False, "清除資料")
        return True
    except storage_lock.StorageLockError:
        return _asks("\n這份資料還沒有由目前版本的服務啟動過，無法得知舊版服務是否正在執行。已經確認舊版服務停止了嗎？")


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.clear_data", description="清除上一場活動的資料（必須先停止服務）")
    parser.add_argument("--yes", action="store_true", help="不詢問；其他檢查照常進行")
    parser.add_argument("--service-stopped", action="store_true",
                        help="這份資料只由舊版服務使用過時需要：表示已經自行確認舊版服務停止")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # 輸出導向檔案時，系統編碼可能沒有這些字；不可因此中斷清除
        stream.reconfigure(errors="replace")
    if not args.yes:
        if not _confirmed() or not (args.service_stopped or _old_service_stopped()):
            print("已取消，沒有改變任何資料。")
            return CANCELLED
        args.service_stopped = True
    try:
        failures = clear(args.service_stopped)
    except (OSError, ValueError, ClearError, storage_lock.StorageLockError, backup.InterruptedRestoreError,
            private_dir.PrivateDirError, account_lock.AccountLockError) as exc:
        print(f"錯誤: {exc}\n沒有清除任何資料。", file=sys.stderr)
        return FAILED
    if failures:
        print("錯誤: 沒有全部清除，以下項目刪不掉：", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        print("請關閉占用檔案的程式後再執行一次。", file=sys.stderr)
        return FAILED
    print(f"已清除：{config.STORAGE_DIR.resolve()}")
    if remaining := _leftovers():
        print(f"以下項目不在清除範圍，仍然保留：{'、'.join(remaining)}")
    print("仍然保留：")
    for text in _kept():
        print(f"  - {text}")
    return CLEARED


if __name__ == "__main__":
    sys.exit(main())
