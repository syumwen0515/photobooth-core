"""正式主機的環境檢查。預設完全唯讀：除了 --report 指定的報告，不寫入任何檔案，也不需要停止服務。

以執行服務的 Windows 帳號，在 backend 資料夾執行：
    ..\\python\\python.exe tools\\check_host.py --origin formal-host --report D:\\photobooth-report
    ..\\python\\python.exe tools\\check_host.py --time-only                  活動開始前只檢查時間
    ..\\python\\python.exe tools\\check_host.py --probe D:\\photobooth-probe   另外試驗磁碟；只寫入這個獨立的空資料夾
"""

import argparse
import json
import os
import platform
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance  # noqa: E402
import acceptance_host as host  # noqa: E402
import acceptance_rules as rules  # noqa: E402
from acceptance_files import Held  # noqa: E402

OK, BAD, UNKNOWN, HUMAN = "符合", "不符合", "無法判斷", "需要人工確認"
MIN_MEMORY_MB = 7.5 * 1024  # 標示 8 GB 的主機，扣掉硬體保留後看到的會少一些
MIN_GENERATION = 12
MIN_FREE_GB = 10
SYNC_FOLDERS = ("onedrive", "dropbox", "google drive", "googledrive", "icloud")
EVERYONE = {"S-1-1-0", "S-1-5-11", "S-1-5-32-545"}  # Everyone、Authenticated Users、Users


class Finding(NamedTuple):
    case: str
    name: str
    state: str
    detail: str


def _system() -> List[Finding]:
    found = []
    release = host.windows_release()
    if release is None:
        found.append(Finding("E1", "Windows 版本", BAD, "這台不是 Windows"))
    else:
        found.append(Finding("E1", "Windows 版本", HUMAN if sys.maxsize > 2 ** 32 else BAD, f"{release}，{'64' if sys.maxsize > 2 ** 32 else '32'} 位元。請確認 Microsoft 仍在支援這個版本"))
    model = host.cpu_model()
    generation = host.intel_generation(model or "")
    found.append(Finding("E1", "處理器", UNKNOWN if generation is None else OK if generation >= MIN_GENERATION else BAD,
                         f"{model or '讀不到型號'}，{os.cpu_count()} 個邏輯核心。基準是 Intel 第 {MIN_GENERATION} 代以上"))
    memory = host.memory()
    total = memory.get("實體記憶體 MB")
    found.append(Finding("E1", "記憶體", UNKNOWN if total is None else OK if total >= MIN_MEMORY_MB else BAD,
                         "，".join(f"{name} {value:,}" for name, value in {**memory, **host.page_file()}.items()) or "讀不到"))
    return found


def _service() -> Optional[Dict[str, Any]]:
    """服務寫在使用權鎖檔裡的說明；只讀取，不取得鎖。服務當掉後內容仍然留著，所以還要確認程序存在。"""
    from app import config, storage_lock
    try:
        info = json.loads(storage_lock.lock_file(config.STORAGE_DIR).read_bytes()[:config.STORAGE_LOCK_INFO_BYTES])
        return info if info["role"] == storage_lock.SERVICE and isinstance(info["pid"], int) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _python() -> List[Finding]:
    version = sys.version_info[:2]
    found = [Finding("E2", "Python 版本", OK if (3, 12) <= version <= (3, 14) else BAD, platform.python_version())]
    service = _service()
    image = host.process_image(service["pid"]) if service else None
    embedded = acceptance.BACKEND.parent / "python" / "python.exe"
    if image is None:
        found.append(Finding("E2", "正式服務的 Python", UNKNOWN, "服務沒有在執行，或這個帳號看不到它。請在服務執行中，以服務帳號再檢查一次"))
    else:
        try:
            same = image.samefile(embedded) if embedded.exists() else None
        except OSError:
            same = None
        try:
            same_tool = image.samefile(sys.executable)
        except OSError:
            same_tool = False
        found.append(Finding("E2", "正式服務的 Python", UNKNOWN if same is None else OK if same else BAD,
                             {True: "服務使用 python 資料夾裡的 Python", False: "服務使用另一個 Python", None: "找不到 python 資料夾，無法比對"}[same]))
        found.append(Finding("E2", "執行這次檢查的 Python", OK if same_tool else BAD, "和服務使用的相同" if same_tool else "和服務使用的不同，請用 python 資料夾裡的 Python 執行"))
        used = host.process_memory(service["pid"]) if service else None
        found.append(Finding("E2", "服務目前的記憶體", UNKNOWN if used is None else HUMAN, "讀不到" if used is None else f"{used:,} MB，只記錄"))
    return found


def _packages() -> List[Finding]:
    from importlib import metadata

    import check_environment
    try:
        wanted = check_environment.locked(check_environment.LOCK_FILE.read_text(encoding="utf-8"))
        problems = check_environment.problems(wanted, metadata.distributions(), Path(sys.prefix).resolve())
    except Exception as error:
        return [Finding("E3", "套件與鎖檔", UNKNOWN, f"無法檢查（{type(error).__name__}）")]
    return [Finding("E3", "套件與鎖檔", BAD if problems else OK, f"{len(problems)} 個套件不符，請執行 tools/check_environment.py 查看" if problems
                    else f"{len(wanted)} 個套件完全相同，沒有 bleach")]


def _storage() -> List[Finding]:
    from app import config
    try:
        storage = acceptance.real_folder(config.STORAGE_DIR, "storage")
    except acceptance.UnsafePathError as error:
        return [Finding("E4", "storage 位置", BAD if config.STORAGE_DIR.exists() else UNKNOWN, str(error))]
    synced = any(name in str(storage).lower() for name in SYNC_FOLDERS)
    found = [Finding("E4", "storage 位置", BAD if synced else OK, "在雲端同步的資料夾裡" if synced else "是真正的資料夾，不在常見的同步資料夾裡")]
    drive, system = host.volume(storage)
    found.append(Finding("E4", "磁碟種類", UNKNOWN if drive is None else OK if drive == "本機固定磁碟" else BAD, drive or "讀不到"))
    found.append(Finding("E4", "檔案系統", UNKNOWN if system is None else OK if system == "NTFS" else BAD, system or "讀不到"))
    usage = shutil.disk_usage(storage)
    found.append(Finding("E4", "磁碟空間", OK if usage.free >= MIN_FREE_GB * acceptance.GB else BAD,
                         f"共 {usage.total / acceptance.GB:,.1f} GB，可用 {usage.free / acceptance.GB:,.1f} GB；至少要 {MIN_FREE_GB} GB，效能量測另外依預估"))
    others = {"受保護資料夾": config.MFA_SECRETS_DIR, "日誌": config.LOG_DIR, "備份工作資料夾": config.BACKUP_WORK_DIR}
    mixed = [name for name, path in others.items() if path.exists() and acceptance.overlaps(storage, path)]
    found.append(Finding("E4", "資料夾彼此分開", BAD if mixed else OK, f"和 storage 重疊：{'、'.join(mixed)}" if mixed else "受保護資料夾、日誌與備份都在 storage 之外"))
    return found


def _permissions() -> List[Finding]:
    from app import config, private_dir
    admin = host.member_of_administrators()
    found = [Finding("E6", "目前帳號", UNKNOWN if admin is None else BAD if admin else HUMAN,
                     "是系統管理員；服務應該使用一般帳號" if admin else "不是系統管理員。請確認它就是執行服務的帳號" if admin is False else "查不到群組")]
    writable = all(os.access(path, os.R_OK | os.W_OK) for path in (config.STORAGE_DIR, config.LOG_DIR) if path.exists())
    found.append(Finding("E6", "storage 與日誌可以寫入", HUMAN if writable else BAD, "系統回報可以寫入，沒有實際試寫" if writable else "這個帳號不能寫入"))
    if host.WINDOWS:
        from app import windows_acl
        try:
            open_to_all = {sid for kind, sid in windows_acl.read(config.STORAGE_DIR).entries if kind == "A"} & EVERYONE
            found.append(Finding("E6", "storage 的權限", HUMAN if open_to_all else OK, "這台電腦的一般使用者也有權限，請確認是否需要" if open_to_all else "沒有開放給所有人"))
        except OSError:
            found.append(Finding("E6", "storage 的權限", UNKNOWN, "讀不到權限"))
    if not private_dir.exists():
        return found + [Finding("E7", "受保護資料夾", UNKNOWN, "還沒有建立，請先啟動一次服務")]
    problem = private_dir.problem()
    found.append(Finding("E7", "受保護資料夾", BAD if problem else OK, "權限或擁有者不正確，請執行 app.settings_cli mfa-check 查看" if problem else "只有服務帳號、SYSTEM 與 Administrators 能使用"))
    key = config.MFA_SECRETS_DIR / "mfa-master-key.json"
    found.append(Finding("E7", "主金鑰", UNKNOWN if problem else OK if key.is_file() else BAD, "有金鑰檔，沒有讀取內容" if key.exists() else "沒有金鑰檔"))
    return found


def _time() -> List[Finding]:
    from app import config, private_dir
    minutes = -(time.altzone if time.localtime().tm_isdst else time.timezone) // 60
    found = [Finding("E8", "時區", OK if minutes == 480 else BAD, f"和世界標準時間相差 {minutes / 60:+g} 小時；台北是 +8")]
    synced = host.clock_source()
    found.append(Finding("E8", "自動校時", OK if synced else HUMAN,
                         "Windows 時間服務已經同步" if synced else "沒有同步，或查不到。離線時可以繼續，請對照手機的時間"))
    now = time.time()
    found.append(Finding("E8", "目前的主機時間", HUMAN, f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}，請對照手機，相差不超過 1 分鐘"))
    try:
        raw = private_dir.read_file(config.PICKUP_CLOCK_FILE_NAME, "取件期限的時間紀錄") if private_dir.exists() else None
        if raw is None:
            found.append(Finding("E8", "最後的時間紀錄", OK, "沒有時間紀錄：這台主機還沒有用過取件期限"))
        else:
            record = json.loads(raw)
            behind = now < record["seen_at"] - config.PICKUP_CLOCK_TOLERANCE_SECONDS
            doubt = record["doubt"] is not None
            found.append(Finding("E8", "最後的時間紀錄", BAD if behind else HUMAN if doubt else OK,
                                 "主機時間比服務最後確認的時間早，請先校正" if behind else "服務正在等 admin 確認主機時間" if doubt else "主機時間沒有早於最後確認的時間"))
    except (private_dir.PrivateDirError, ValueError, KeyError, TypeError):
        found.append(Finding("E8", "最後的時間紀錄", UNKNOWN, "這個帳號讀不到，或內容不正確。請以服務帳號執行"))
    return found


def _probe(folder: Path, formal: List[Path]) -> List[Finding]:
    """只在自己建立的子資料夾試驗：改變時間、檔案鎖、整份替換與磁碟延遲。"""
    from app import config, file_times
    from app.persistence import atomic_write_bytes
    with acceptance.Workspace(folder, "probe", formal) as space, Held(space.folder.parent) as base, Held(space.folder, base) as held:
        work = space.folder

        def unchanged() -> None:  # 試驗的程式用一般路徑寫入，所以每一項之前都確認資料夾沒有被調換
            if not held.at_path():
                raise acceptance.UnsafePathError("試驗的資料夾被調換，已經停止")
        try:
            same = config.STORAGE_DIR.exists() and os.stat(config.STORAGE_DIR).st_dev == os.stat(work).st_dev
        except OSError:
            same = False
        found = [Finding("E5", "試驗的磁碟", OK if same else BAD, "和 storage 是同一個磁碟區" if same else "和 storage 不是同一個磁碟區，下面的結果不能代表 storage")]
        unchanged()
        changed = file_times.works_in(work)
        found.append(Finding("E5", "檔案改變時間", UNKNOWN if changed is None else OK if changed else BAD, {True: "可以使用", False: "看不出內容被換過", None: "無法試驗"}[changed]))
        unchanged()
        found.append(_lock_probe(held))
        target, large = work / "replace", (b"1" * 200_000, b"2" * 200_000)
        complete = True
        for index in range(20):
            unchanged()
            atomic_write_bytes(target, large[index % 2])
            complete = complete and target.read_bytes() == large[index % 2]
        found.append(Finding("E5", "整份替換", OK if complete and [path.name for path in work.glob("*replace*")] == ["replace"] else BAD,
                             "替換 20 次都是完整的新內容，沒有留下暫存檔。斷電時的行為要另外在測試機驗收"))
        unchanged()
        writes, reads = host.disk_latency(work, 50)
        found.append(Finding("E5", "磁碟延遲", HUMAN, f"寫入並等待完成：P50 {rules.percentile(writes, 50):.2f}、P95 {rules.percentile(writes, 95):.2f} ms；讀取 P95 {rules.percentile(reads, 95):.2f} ms。只記錄"))
    return found


_LOCK_CHILD = """
import os, sys
fd = os.open(sys.argv[1], os.O_RDWR)
try:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(7)
"""


def _lock_probe(work: Held) -> Finding:
    """第二個程序拿不到鎖；放開之後就拿得到。"""
    import subprocess

    def other() -> int:
        return subprocess.run([sys.executable, "-X", "utf8", "-c", _LOCK_CHILD, str(work.path / "lock")], timeout=60).returncode
    with work.create("lock") as file:
        file.write(b"0" * 16)
        file.seek(0)  # 也會寫入磁碟；Windows 的鎖從目前的位置開始
        descriptor = file.fileno()
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = other()
    works = (held, other()) == (7, 0)
    return Finding("E5", "檔案鎖", OK if works else BAD, "第二個程序拿不到鎖，放開之後可以取得" if works else "檔案鎖沒有作用")


SCHEMA = {
    "檢查": [{"編號": acceptance.Matches(r"E\d"), "項目": acceptance.Text(40), "結果": acceptance.OneOf(OK, BAD, UNKNOWN, HUMAN), "說明": acceptance.Text(400)}],
    "項目結果": [{"編號": acceptance.Matches(r"E\d"), "情境": acceptance.Text(60), "判定": acceptance.OneOf(*rules.RULES["statuses"]), "說明": acceptance.Text(200)}],
}


def verdicts(found: List[Finding]) -> List[Dict[str, str]]:
    """一個編號裡有「不符合」就是未通過；有「無法判斷」或「需要人工確認」時，這個工具不能替人宣告通過。"""
    result = []
    for case in sorted({finding.case for finding in found}):
        states = {finding.state for finding in found if finding.case == case}
        status, reason = (rules.FAIL, "有不符合的項目") if BAD in states else (rules.UNDECIDED, "有無法判斷的項目") if UNKNOWN in states \
            else (rules.WAITING, "有需要人工確認的項目") if HUMAN in states else (rules.PASS, "全部符合")
        result.append({"編號": case, "情境": "環境檢查", "判定": status, "說明": reason})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="正式主機的環境檢查（預設唯讀）")
    parser.add_argument("--probe", type=Path, help="在這個獨立的空資料夾試驗磁碟；要和 storage 同一顆磁碟，但不能在服務的資料夾裡")
    parser.add_argument("--time-only", action="store_true", help="只檢查時間（活動開始前）")
    acceptance.add_report_options(parser, "E0")
    acceptance.add_safety_options(parser)
    args = parser.parse_args()
    report = acceptance.Report("check_host", args, "只檢查時間" if args.time_only else "整台主機")
    try:
        from app import config
    except Exception as error:
        raise acceptance.AcceptanceError(f"讀不到服務的設定（{type(error).__name__}），請先執行 app.settings_cli show 查看原因") from error
    if not config.STORAGE_DIR.exists():
        print("⚠ 這份程式還沒有 storage，可能還沒有啟動過，或服務的環境變數指向別處", file=sys.stderr)
    found = _time() if args.time_only else [*_system(), *_python(), *_packages(), *_storage(), *_permissions(), *_time()]
    if args.probe:
        found += _probe(args.probe, args.formal_storage)
    elif not args.time_only:
        found.append(Finding("E5", "磁碟試驗", UNKNOWN, "沒有執行，需要加上 --probe"))
    lines = [f"[{finding.state}] {finding.case} {finding.name}：{finding.detail}" for finding in found]
    print("\n".join(lines))
    if args.report:
        content = {"檢查": [{"編號": finding.case, "項目": finding.name, "結果": finding.state, "說明": finding.detail} for finding in found], "項目結果": verdicts(found)}
        for path in report.save(args.report, content, SCHEMA, lines, formal=args.formal_storage):
            print(f"報告：{path}")
    return acceptance.FAILED if any(finding.state == BAD for finding in found) else \
        acceptance.CANNOT_DECIDE if any(finding.state == UNKNOWN for finding in found) else 0


if __name__ == "__main__":
    sys.exit(acceptance.run(main))
