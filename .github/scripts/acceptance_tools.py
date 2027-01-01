"""用正式 Windows 服務的嵌入版 Python，實際執行每一個驗收工具的小型案例，並核對錯誤時的結束代碼。

用法：python\\python.exe .github\\scripts\\acceptance_tools.py <空資料夾> <基準版本的 backend 資料夾>
全部使用合成的資料；報告印在紀錄裡，不上傳。
"""

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
WORK, BASELINE = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
OK, FAILED, USAGE, UNSAFE, UNDECIDED, NO_SPACE = 0, 1, 2, 3, 4, 5
failures = []

# 建立一份真正的取件資料：兩張照片、有授權紀錄
INSTALL = """
import sys
sys.path.insert(0, sys.argv[1])
from app import config
config.create_storage_dirs()
from app import app_state, master_key, photo_library, pickup_access, pickup_codes
pickup_access.before_private_dir()
master_key.prepare()
pickup_codes.load_photo_codes()
photo_library.take_in_existing()
for name in ('1767200000000_A.jpg', '1767200000001_B.jpg'):
    (config.INCOMING_DIR / name).write_bytes(name.encode())
    assert pickup_codes.issue_code(name).code
"""


def run(expected, script, *arguments, says="", **environment):
    """says：輸出裡一定要有的文字。程式崩潰時的結束代碼也是 1，所以預期失敗的案例要確認是預期的原因。"""
    done = subprocess.run([sys.executable, *([str(BACKEND / script)] if script else []), *map(str, arguments)], cwd=BACKEND, text=True, encoding="utf-8",
                          errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600, env={**os.environ, "PYTHONUTF8": "1", **environment})
    right = done.returncode == expected and says in done.stdout and "Traceback" not in done.stdout
    print(f"::group::{'OK' if right else 'WRONG'} exit {done.returncode}, expected {expected}: {script or 'setup'} {' '.join(map(str, arguments[:1]))}")
    print(done.stdout)
    print("::endgroup::", flush=True)
    if not right:
        failures.append(f"{script} exit {done.returncode}, expected {expected}" + (f" with: {says}" if says else "") + (" (crashed)" if "Traceback" in done.stdout else ""))
    return done.stdout


def tree(folder):
    """每一個檔案的大小、修改時間與內容雜湊，以及每一個資料夾。"""
    return {path.relative_to(folder).as_posix(): [path.stat().st_size, path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()] if path.is_file() else "folder"
            for path in sorted(folder.rglob("*"))}


@contextlib.contextmanager
def untouched(folder, name, kept):
    """前後比對正式資料的替身：檔案清單、修改時間與內容雜湊都必須相同。"""
    before = tree(folder)
    yield
    after = tree(folder)
    kept[name] = {"before": before, "after": after, "same": before == after}
    print(f"isolation {name}: {len(before)} entries, same: {before == after}")
    for path, about in before.items():
        print(f"  {path} {about if about == 'folder' else about[2][:16]}", "" if after.get(path) == about else "CHANGED")
    if before != after:
        failures.append(f"the formal stand-in changed: {name}")


def isolation(formal, temp):
    """正式資料替身（合成）在正常執行、拒絕執行、執行中斷與清理失敗時都不能改變。"""
    kept, service = {}, formal.parent
    for name, body in {"storage/accounts.json": "[]", "storage/photo_codes.json": "{}", "storage/incoming/guest-1.jpg": "one", "storage/incoming/guest-2.jpg": "two",
                       ".photobooth-secrets/pickup-ledger.json": "{}", "logs/app.log": "line"}.items():
        (service / name).parent.mkdir(parents=True, exist_ok=True)
        (service / name).write_text(body)
    names = ("--formal-storage", formal)
    small = ("benchmarks/bench_pickup_sessions.py", "--history", 50, "--rounds", 3, "--lookups", 5, "--photo-mb", 0.05, "--sessions", 2, "--heavy", 1, "--scale", "60:20:50", *names)
    with untouched(service, "normal", kept):
        run(UNDECIDED, *small, "--temp", temp)
        run(OK, "tools/make_test_photos.py", "make", "--temp", temp, "--count", 2, "--size-mb", 0.1, *names)
        run(OK, "tools/acceptance.py", "clean", "--temp", temp, "--yes")
    with untouched(service, "refused", kept):
        for target in (formal, formal / "incoming", service, service / "logs"):
            run(UNSAFE, *small, "--temp", target)
        run(UNSAFE, "tools/check_host.py", "--probe", formal / "incoming", *names)
        run(UNSAFE, "tools/acceptance.py", "clean", "--temp", formal, "--yes")
        run(UNSAFE, "tools/acceptance_batch.py", "start", "--batch", service / "logs", *names)
    with untouched(service, "interrupted", kept):
        process = subprocess.Popen([sys.executable, str(BACKEND / small[0]), *map(str, small[1:]), "--temp", str(temp), "--profile", "stress-B1", "--load-seconds", "60"], cwd=BACKEND,
                                   env={**os.environ, "PYTHONUTF8": "1"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not list(temp.glob("photobooth-bench-*/storage/incoming/*")):
            time.sleep(0.1)
        time.sleep(1)
        process.kill()  # 強制結束，沒有機會清理
        process.wait()
        time.sleep(3)  # 量測程序會自己發現並結束
        left = list(temp.glob("photobooth-bench-*"))
        if len(left) != 1 or not (left[0] / ".photobooth-acceptance.json").is_file():
            failures.append("an interrupted run did not leave a folder that can be recognised")
        print(f"interrupted: {[path.name for path in left]} is kept and marked")
    with untouched(service, "cleanup-failure", kept):
        (foreign := temp / "photobooth-bench-not-ours").mkdir()
        (foreign / "family.txt").write_text("keep")
        held = contextlib.nullcontext()
        if os.name == "nt":  # 檔案正在使用：刪不掉，而且要說沒有刪乾淨
            held = next(path for path in left[0].rglob("*") if path.is_file() and path.name != ".photobooth-acceptance.json").open("rb")
        with held:
            shown = run(FAILED if os.name == "nt" else OK, "tools/acceptance.py", "clean", "--temp", temp, "--yes")
            print(shown)
            if os.name == "nt" and not (left[0] / ".photobooth-acceptance.json").is_file():
                failures.append("a failed cleanup lost the mark")
        if (foreign / "family.txt").read_text() != "keep":
            failures.append("cleanup changed a folder it did not make")
        (foreign / "family.txt").unlink()
        foreign.rmdir()
        run(OK, "tools/acceptance.py", "clean", "--temp", temp, "--yes")
        if list(temp.glob("photobooth-*")):
            failures.append("cleanup left something behind")
    (WORK / "isolation.json").write_text(json.dumps(kept, ensure_ascii=False, indent=1), encoding="utf-8")


def batches(formal, temp):
    """批次、人工紀錄、彙整與分階段工具。在這台測試機產生，只測試工具，不是任何正式主機的結果，所以不印出報告。"""
    folders = [WORK / name for name in ("batch-host", "batch-other", "batch-machine", "official")]
    for folder in folders:
        folder.mkdir()
    (mine, other, machine, official), names, batch = folders, ("--formal-storage", formal), "tools/acceptance_batch.py"
    run(FAILED, "tools/check_host.py", "--origin", "formal-host", "--report", official, *names, says="--batch")
    run(OK, batch, "start", "--batch", mine, *names)
    run(OK, batch, "start", "--batch", other, *names)
    run(OK, batch, "join", "--batch", machine, "--from", mine / "batch.json", "--origin", "test-machine", *names)
    record = ("record", "--report", official, "--executed", "yes", "--conditions", "yes", *names)
    run(OK, batch, *record, "--case", "O1", "--origin", "formal-host", "--batch", mine)
    run(OK, batch, *record, "--case", "L1", "--origin", "test-machine", "--batch", machine)
    run(OK, batch, *record, "--case", "O2", "--origin", "formal-host", "--batch", other)
    run(FAILED, batch, *record, "--case", "T1", "--origin", "formal-host", "--batch", mine, says="不能用人工紀錄")
    summary = ("summary", "--report", official, "--batch", mine, *names)
    run(FAILED, batch, *summary, says="沒有登記：1 份")  # 測試機的登記紀錄還沒有一起複製來
    journal = next(machine.glob("journal-*.jsonl"))
    (official / journal.name).write_bytes(journal.read_bytes())
    shown = run(UNDECIDED, batch, *summary, says="其他主機的歷史報告：1 份")
    for text in ("接受的報告：2 份", "O2 ", "是否具備送審條件：否"):
        if text not in shown:
            failures.append(f"the summary does not say: {text}")
    run(OK, "tools/acceptance.py", "matrix", "--reports", official, "--batch", mine)
    # 失敗、成功、處理、再次成功：只有最後的成功能解除失敗
    run(FAILED, batch, "record", "--report", official, "--executed", "yes", "--conditions", "no", *names, "--case", "O3", "--origin", "formal-host", "--batch", mine)
    failed = next(official.glob("manual_record-O3-*.json")).stem.rpartition("-")[2]
    run(OK, batch, *record, "--case", "O3", "--origin", "formal-host", "--batch", mine)
    run(OK, batch, "handle", "--id", failed, "--reason", "test-step", "--report", official, "--batch", mine, *names, says="retest")
    run(UNDECIDED, batch, *summary, says="[已處理，等待重新驗收]")
    run(OK, batch, *record, "--case", "O3", "--origin", "formal-host", "--batch", mine)
    run(UNDECIDED, batch, *summary, says="[重新驗收後已修正]")
    report = next(official.glob("manual_record-O1-*.json"))
    report.write_bytes(report.read_bytes()[:100])
    run(FAILED, batch, *summary, says="當次報告損壞：1 份")
    for mode, nights in (("standard", "第 2 晚"), ("full", "第 3 晚")):
        run(OK, "tools/acceptance_run.py", "--mode", mode, "--dry-run", "--hours", 8, "--temp", temp, says=nights)
    shown = run(FAILED, "tools/acceptance_run.py", "--mode", "quick", "--temp", temp, *names, says="工具自檢：完成")  # 這台的時區不是台北
    if "不是驗收結果" not in shown:
        failures.append("quick does not say that it is not an acceptance result")


class Photos(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"x" * 100_000
        self.send_response(200 if "GQQDAA" in self.path else 404)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def main() -> int:
    flags = subprocess.run([sys.executable, "-c", "import sys; print(sys.flags.isolated, sys.flags.no_site, sys.version)"], capture_output=True, text=True).stdout
    embedded = bool(list(Path(sys.executable).parent.glob("python*._pth")))
    print(f"Python: {flags.strip()}, embeddable: {embedded}")
    if os.name == "nt" and not embedded:
        failures.append("this is not the embeddable Python")
    folders = {name: WORK / name for name in ("temp", "report", "cases", "formal/storage", "install/storage/incoming", "secrets-parent")}
    for folder in folders.values():
        folder.mkdir(parents=True)
    temp, report, cases, formal, install = folders["temp"], folders["report"], folders["cases"], folders["formal/storage"], WORK / "install" / "storage"
    (formal / "accounts.json").write_text("[]")

    # check_host：執行的主機不符合基準（時區、處理器），所以預期未通過；重點是每一項都查得到而且能產生報告
    shown = run(FAILED, "tools/check_host.py", "--report", report, "--probe", temp)
    for item in ("E1 記憶體", "E2 Python 版本", "E5 檔案鎖", "E5 整份替換", "E8 時區"):
        if item not in shown:
            failures.append(f"check_host did not check: {item}")
    # 只看結束代碼不夠：有一項不符合就是 1，其他項目判定錯誤也看不出來
    checked = json.loads(next(report.glob("check_host-*.json")).read_text(encoding="utf-8"))
    verdicts = {row["編號"]: row["判定"] for row in checked["項目結果"]}
    states = {(row["編號"], row["項目"]): row["結果"] for row in checked["檢查"]}
    worst = {"不符合": "未通過", "無法判斷": "無法判定", "需要人工確認": "等待人工決策", "符合": "通過"}
    for number in range(1, 9):
        found = {state for (case, _name), state in states.items() if case == f"E{number}"}
        expected = next((verdict for state, verdict in worst.items() if state in found), None)
        if verdicts.get(f"E{number}") != expected:
            failures.append(f"check_host: E{number} is {verdicts.get(f'E{number}')}, its checks say {expected}")
    required = {"E1": ("Windows 版本", "處理器", "記憶體"), "E2": ("Python 版本",), "E3": ("套件與鎖檔",), "E4": ("storage 位置",),
                "E5": ("檔案改變時間", "檔案鎖", "整份替換", "磁碟延遲"), "E6": ("目前帳號",), "E7": ("受保護資料夾",), "E8": ("時區", "自動校時", "目前的主機時間", "最後的時間紀錄")}
    for item in ((case, name) for case, names in required.items() for name in names):
        if item not in states:
            failures.append(f"check_host did not report {item[0]} {item[1]}")
    for item in (("E2", "Python 版本"), *([("E3", "套件與鎖檔")] if os.name == "nt" else []), ("E5", "檔案改變時間"), ("E5", "檔案鎖"), ("E5", "整份替換")):
        if states.get(item) != "符合":
            failures.append(f"check_host: {item[1]} is {states.get(item)}")
    run(UNSAFE, "tools/check_host.py", "--probe", formal)
    run(USAGE, "tools/check_host.py", "--case", "E0-guest.jpg")
    run(USAGE, "tools/check_host.py", "--unknown")

    photos = ("--formal-storage", formal)
    run(UNSAFE, "tools/acceptance.py", "mark-test-install", "--storage", formal, "--formal-storage", install)
    run(OK, "tools/acceptance.py", "mark-test-install", "--storage", install, *photos)
    run(OK, "tools/make_test_photos.py", "make", "--temp", temp, "--count", 2, "--size-mb", 0.1, *photos)
    source = next(temp.glob("photobooth-photos-*"))
    send = ("send", "--from", source, "--interval", 0, "--seconds", 0.1, *photos)
    run(OK, "tools/make_test_photos.py", *send, "--storage", install, "--report", report)
    run(UNSAFE, "tools/make_test_photos.py", *send, "--storage", formal)
    run(OK, "tools/make_test_photos.py", *send, "--storage", install, "--mode", "overwrite", "--count", 1, "--edited-mb", 0.1)
    run(OK, "tools/make_test_photos.py", *send, "--storage", install, "--mode", "restart", "--count", 1, "--rename", "R")
    run(NO_SPACE, "tools/make_test_photos.py", "make", "--temp", temp, "--reserve-gb", 10 ** 7, *photos)
    run(USAGE, "tools/make_test_photos.py", "make", "--temp", temp)
    run(OK, "tools/acceptance.py", "clean", "--temp", temp, "--yes")

    state = WORK / "state"
    state.mkdir()
    run(OK, "", "-c", INSTALL, BACKEND, PB_TEST_STORAGE_DIR=str(state / "storage"), MFA_SECRETS_DIR=str(state / ".photobooth-secrets"), LOG_DIR=str(state / "logs"),
        BACKUP_WORK_DIR=str(state / "backup_work"))
    case = ("--case", "T1", "--cases", cases, "--storage", state / "storage")
    compare = ("compare", *case, "--executed", "yes", "--conditions", "yes", "--report", report)
    run(FAILED, "tools/pickup_state.py", "start", "--case", "D3", *case[2:], says="這個案例不能用狀態比對")
    run(OK, "tools/pickup_state.py", "start", *case)
    run(UNDECIDED, "tools/pickup_state.py", "compare", *case, "--executed", "yes")  # 其他通過條件還沒有人工確認
    run(OK, "tools/pickup_state.py", *compare)
    (state / "storage" / "incoming" / "1767200000000_A.jpg").unlink()
    run(FAILED, "tools/pickup_state.py", *compare, says="違反 X1")
    (cases / "case-T1" / "key.json").unlink()
    run(UNDECIDED, "tools/pickup_state.py", *compare)

    small = ("--temp", temp, "--history", 50, "--rounds", 3, "--lookups", 5, "--photo-mb", 0.05)
    run(OK, "benchmarks/bench_pickup.py", *small, "--photos", 30, "--starts", 20, "--baseline-source", BASELINE, "--report", report)
    run(UNSAFE, "benchmarks/bench_pickup.py", "--temp", formal, "--photos", 30)
    run(NO_SPACE, "benchmarks/bench_pickup.py", "--temp", temp, "--photos", 30, "--reserve-gb", 10 ** 7)
    run(USAGE, "benchmarks/bench_pickup.py", "--temp", temp, "--photos", -1)
    unsafe = {"PB_TEST_STORAGE_DIR": str(formal), "MFA_SECRETS_DIR": str(WORK / "formal" / "private"), "LOG_DIR": str(WORK / "formal" / "logs"), "BACKUP_WORK_DIR": str(WORK / "formal" / "backup_work")}
    for script in ("bench_pickup.py", "bench_pickup_sessions.py"):  # 直接執行量測程序，也不能寫進正式資料
        run(UNSAFE, f"benchmarks/{script}", "--child", "--photos", 10, **unsafe)
    if sorted(path.name for path in formal.iterdir()) != ["accounts.json"] or len(list(formal.parent.iterdir())) != 1:
        failures.append("the formal service folder was changed")
    sessions = ("--sessions", 2, "--heavy", 1)
    run(OK, "benchmarks/bench_pickup_sessions.py", *small, *sessions, "--photos", 30, "--seconds", 1)
    run(UNDECIDED, "benchmarks/bench_pickup_sessions.py", *small, *sessions, "--scale", "60:20:50", "--report", report)  # 樣本不足不是通過
    run(UNDECIDED, "benchmarks/bench_pickup_sessions.py", *small, "--scale", "60:20:50", "--profile", "stress-B1", "--load-seconds", 8, "--report", report)
    run(UNSAFE, "benchmarks/bench_pickup_sessions.py", "--temp", formal, "--scale", "60:20")
    run(USAGE, "benchmarks/bench_pickup_sessions.py", "--temp", temp, "--scale", "60:20", "--profile", "unknown")
    if list(temp.iterdir()) not in ([], [temp / ".photobooth-acceptance.json"]):
        failures.append(f"left in the test folder: {[path.name for path in temp.iterdir()]}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Photos)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    links = WORK / "links.txt"
    for code, expected, says in (("GQQDAA", OK, "L11 已量測"), ("GXNEAA", FAILED, "次非預期的錯誤或逾時")):
        links.write_text(f"http://127.0.0.1:{server.server_address[1]}/download/{code}")
        run(expected, "benchmarks/bench_download.py", "--links", links, "--route", "ngrok", "--approved-test-tunnel", "--people", 1, 5, "--rounds", 5, "--report", report, says=says)
    run(USAGE, "benchmarks/bench_download.py", "--links", links, "--route", "ngrok")
    links.write_text(links.read_text().replace("GXNEAA", "GQQDAA"))
    run(FAILED, "benchmarks/bench_download.py", "--links", links, "--route", "local", "--people", 1, "--rounds", 2, "--refused-expected", "--report", report, says="違反 X4")
    watch = ("--links", links, "--route", "ngrok", "--approved-test-tunnel", "--watch", 1)
    run(UNDECIDED, "benchmarks/bench_download.py", *watch, "--report", report)  # 沒有觀察到中斷，不是通過
    run(USAGE, "benchmarks/bench_download.py", *watch, "--refused-expected")
    server.shutdown()

    isolation(formal, temp)
    batches(formal, temp)
    run(OK, "tools/acceptance.py", "matrix")
    for path in sorted(report.glob("*.txt")):
        print(f"::group::{path.name}\n{path.read_text(encoding='utf-8')}\n::endgroup::")
    if any("ci-fake-token" in path.read_text(encoding="utf-8") for path in report.iterdir()):
        failures.append("a report holds a credential")
    if len(list(report.glob("*.txt"))) != 11:
        failures.append(f"expected 11 reports, found {len(list(report.glob('*.txt')))}")
    print("\n".join(f"::error::{failure}" for failure in failures) or "All acceptance tools work with this Python.")
    return bool(failures)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
