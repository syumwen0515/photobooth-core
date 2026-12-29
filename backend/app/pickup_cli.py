"""退回不支援取件授權的舊版之前執行。必須先停止網站服務：

    python -m app.pickup_cli prepare-downgrade          顯示張數與限制，輸入 Y 才執行
    python -m app.pickup_cli prepare-downgrade --yes    不詢問；使用權與資料的檢查照常進行

舊版只看 photo_codes.json，不認識停用、暫停與期限。這裡取消對外通道的啟動授權、暫停所有有效的取件，並清空
photo_codes.json，讓客人手上的取件碼在舊版都不能使用。照片、授權與歷史紀錄都不刪除，回到新版後由 admin 確認開放。

執行順序：取消通道授權 → 暫停取件 → 清空 photo_codes.json。中途失敗或中斷時只會比較嚴；再執行一次就會繼續做完。
"""

import argparse
import sys
from typing import Dict, List

from app import account_lock, backup, clear_data, config, persistence, pickup_access, private_dir, storage_lock

DONE, FAILED, CANCELLED = 0, 1, 3  # 和 clear_data 相同

LIMITS = """退回舊版後的限制：
  - 舊版沒有停用、暫停與期限，也不核對照片有沒有被換掉。
  - 舊版啟動時會替每一張照片產生新的取件碼，這些碼在舊版可以取件，但只有後台看得到。不要交給客人。
  - 舊版收到的新照片（包含客人的自拍）同樣有可以使用的取件碼，舊版沒有辦法關閉取件頁。
  - 因此不要在舊版開啟 ngrok、Cloudflare 或 LINE，也不要讓客人連到這台主機；這個指令不能替你擋下區域網路的連線。
  - 已經下載的照片、截圖與瀏覽器先前保存的內容無法收回。
回到新版時：放回同一個受保護資料夾，啟動後由 admin 在後台「照片」頁確認並開放；已停用的取件碼不會恢復，
舊版替既有照片產生的取件碼不採用，舊版期間的新照片先暫停。"""


class PrepareError(RuntimeError):
    """開始之前就拒絕，資料沒有改變。"""


def _show(counts: Dict[str, int]) -> None:
    print(f"\n資料位置：{config.STORAGE_DIR.resolve()}")
    print(f"照片 {counts['photos']} 張，取件授權 {counts['grants']} 筆（包含補發之前的）：")
    print(f"  - 目前可以取件，會改為暫停：{counts['active']} 張（其中有期限的 {counts['limited']} 張）")
    print(f"  - 已經暫停，維持不變：{counts['held']} 張")
    print(f"  - 已經停用，維持不變：{counts['revoked']} 張")
    print(f"  - 已經過期，維持不變：{counts['expired']} 張")
    if counts["missing"]:
        print(f"  - 另外有 {counts['missing']} 張找不到照片檔案，紀錄照樣保留")
    print("會取消對外通道的啟動授權，並清空給舊版使用的 photo_codes.json。不刪除任何照片、授權與歷史紀錄。\n")
    print(LIMITS)


def _asks(question: str) -> bool:
    try:
        return input(f"\n{question} (Y/N) ").strip().upper() == "Y"
    except EOFError:
        return False


def _check_result() -> None:
    """完成後從磁碟重新讀一次，不靠記憶體裡的內容判斷成功。"""
    if persistence.read_json(config.PHOTO_CODES_FILE, lambda value: value == {}) is None or pickup_access.downgrade_preview()["active"]:
        raise OSError("保存後的內容不正確，仍有取件碼可以使用")
    if private_dir.read_file(config.TUNNEL_STATE_FILE_NAME, "通道啟動授權") is not None:
        raise OSError("對外通道的啟動授權沒有取消")


def prepare(yes: bool, service_stopped: bool) -> int:
    """從檢查到完成都持有 storage 使用權，服務不能在中途啟動。"""
    storage_lock.require_known_service(config.STORAGE_DIR, service_stopped, "準備退版")
    with storage_lock.hold(config.STORAGE_DIR, storage_lock.DOWNGRADE):
        if storage_lock.restore_unfinished(config.STORAGE_DIR):
            raise PrepareError("上次還原還沒有處理完，storage 可能不完整。請先啟動一次服務，讓它回到完整的資料")
        clear_data.refuse_unusable_private_dir()
        if not private_dir.exists():
            raise PrepareError("找不到受保護資料夾，無法確認取件授權。請確認指令與服務使用相同的 MFA_SECRETS_DIR")
        _show(pickup_access.downgrade_preview())
        if not yes and not _asks("確定要停止所有取件並準備退版嗎？"):
            print("已取消，沒有改變任何資料。")
            return CANCELLED
        with account_lock.hold_if_usable():  # 伺服器指令也會寫入 storage
            try:
                clear_data.cancel_tunnel_approval()
                config.TUNNEL_STATE_LEGACY_FILE.unlink(missing_ok=True)  # 更早的版本會依它自動啟動通道
                held = pickup_access.prepare_downgrade()
                _check_result()
            except (OSError, private_dir.PrivateDirError) as exc:
                print(f"錯誤: {getattr(exc, 'strerror', None) or exc}\n退版準備沒有完成，還不能安裝舊版。已經暫停的取件不會恢復；"
                      "處理後請再執行一次。", file=sys.stderr)
                return FAILED
    print(f"\n已完成：暫停 {held} 張照片的取件，對外通道不會自動啟動。")
    print("請先備份 storage 與受保護資料夾，再安裝舊版。這份備份與受保護資料夾要保留到回到新版為止。")
    return DONE


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.pickup_cli", description="取件授權的離線指令（必須先停止服務）")
    commands = parser.add_subparsers(dest="command", required=True)
    downgrade = commands.add_parser("prepare-downgrade", help="退回不支援取件授權的舊版之前執行：停止所有取件")
    downgrade.add_argument("--yes", action="store_true", help="不詢問；其他檢查照常進行")
    downgrade.add_argument("--service-stopped", action="store_true",
                           help="這份資料只由舊版服務使用過時需要：表示已經自行確認舊版服務停止")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # 輸出導向檔案時，系統編碼可能沒有這些字
        stream.reconfigure(errors="replace")
    try:
        return prepare(args.yes, args.service_stopped)
    except (OSError, ValueError, PrepareError, clear_data.ClearError, storage_lock.StorageLockError,
            private_dir.PrivateDirError, account_lock.AccountLockError) as exc:
        print(f"錯誤: {exc}\n沒有改變任何資料。", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
