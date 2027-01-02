"""Linux 正式服務的正常停止驗證。只在 CI 的一次性主機執行；情境與判定在 service_stop.py。

原封不動安裝 deploy/photobooth.service，以 systemctl 停止。程式要先放在 /opt/photobooth-core（見 windows-service-stop.yml）。
正常停止時 uvicorn 走完停止流程，再以收到的 SIGTERM 結束自己，所以正常的代碼是 -15，而 systemd 記為 success。

用法：python linux_service_stop.py <空的工作資料夾>（root）
"""

import os
import pwd
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from service_stop import BACKEND, ROOT, Host, run  # noqa: E402

UNIT, USER, PORT = "photobooth.service", "photobooth", 8000


def show(*names: str) -> dict:
    return dict(line.split("=", 1) for line in run("systemctl", "show", UNIT, "-p", ",".join(names)).splitlines())


class Process:
    """服務的主程序。結束時間與代碼由 systemd 記錄。"""

    name = "python"

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def _ended(self) -> "dict | None":
        now = show("ExecMainPID", "ExecMainCode", "ExecMainStatus", "ExecMainExitTimestampMonotonic")
        return now if int(now["ExecMainPID"]) == self.pid and now["ExecMainCode"] != "0" else None

    def exited(self) -> bool:
        return self._ended() is not None

    def code(self) -> "int | None":
        if not (now := self._ended()):
            return None
        return int(now["ExecMainStatus"]) * (1 if now["ExecMainCode"] == "1" else -1)  # 1 是自己結束，其他是被訊號結束

    def ended_at(self) -> "float | None":
        if not (now := self._ended()):
            return None
        return time.time() - time.monotonic() + int(now["ExecMainExitTimestampMonotonic"]) / 1e6


class LinuxHost(Host):
    normal_code = -15
    python = ROOT / ".venv" / "bin" / "python"

    def __init__(self, work: Path) -> None:
        data = work / "data"
        super().__init__(work, PORT, data)
        self.environment = {"PB_TEST_STORAGE_DIR": self.storage, "LOG_DIR": self.logs, "MFA_SECRETS_DIR": data / "secrets",
                            "BACKUP_WORK_DIR": data / "backup_work"}

    def install(self) -> None:
        run("install", "-d", "-o", USER, "-g", USER, "-m", "0700", self.data)
        file = Path("/etc/photobooth-core/environment")
        file.parent.mkdir(mode=0o755, exist_ok=True)
        file.touch(mode=0o600)
        file.write_text("".join(f"{key}={value}\n" for key, value in self.environment.items()), encoding="utf-8")
        shutil.copy(ROOT / "deploy" / UNIT, "/etc/systemd/system")
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", UNIT)  # 文件的安裝步驟；沒有啟用的服務停止後，systemd 會丟掉它的結束代碼與時間
        print("systemd", show("TimeoutStopUSec", "KillMode", "KillSignal"), flush=True)

    def start_service(self) -> None:
        run("systemctl", "start", UNIT)

    def request_stop(self) -> None:
        run("systemctl", "stop", "--no-block", UNIT)

    def force_stop(self) -> None:
        run("systemctl", "kill", "--signal=SIGKILL", UNIT)
        run("systemctl", "stop", "--no-block", UNIT)  # 不讓 Restart=on-failure 重新啟動

    def log(self) -> str:
        return run("journalctl", "-u", UNIT, "-o", "cat", "--no-pager")

    def processes(self) -> list:
        return [Process(int(show("MainPID")["MainPID"]))]

    def after_stop(self) -> "tuple[dict, list]":
        state = show("ActiveState", "Result")
        uid = pwd.getpwnam(USER).pw_uid
        left = [path.name for path in Path("/proc").glob("[0-9]*") if path.exists() and path.stat().st_uid == uid]
        opened = [link for path in Path("/proc").glob("[0-9]*/fd/*") if (link := self._target(path)).startswith(f"{self.data}/")]
        lock = self._storage_lock()
        wrong = [] if state == {"ActiveState": "inactive", "Result": "success"} else [f"服務狀態 {state['ActiveState']}、{state['Result']}"]
        wrong += [f"殘留程序 {len(left)} 個"] if left else []
        wrong += [f"storage 使用權{lock}"] if lock != "已釋放" else []
        wrong += [f"被占用的檔案：{Path(name).name}" for name in opened]
        for pid in left:  # 已經記錄，下一個情境要從乾淨的狀態開始
            run("kill", "-9", pid, check=False)
        return {"service": " ".join(state.values()), "left_processes": len(left), "storage_lock": lock, "locked_files": opened}, wrong

    @staticmethod
    def _target(path: Path) -> str:
        try:
            return os.readlink(path)
        except OSError:  # 程序剛好結束
            return ""

    def _storage_lock(self) -> str:
        return self.as_service("import sys\nfrom app import config, storage_lock\n"
                               "try:\n    with storage_lock.hold(config.STORAGE_DIR, storage_lock.BACKUP): print(end='已釋放')\n"
                               "except storage_lock.StorageLockError: print(end='仍被占用')\n")

    def as_service(self, script: str) -> str:
        environment = [f"{key}={value}" for key, value in self.environment.items()]
        # 內容從標準輸入傳入：測試密碼不會出現在命令列
        return run("sudo", "-u", USER, "env", "PYTHONUTF8=1", *environment, self.python, "-c", "import sys; exec(sys.stdin.read())",
                   cwd=BACKEND, input=script.encode(), keep_errors=False)

    def hand_over(self, path: Path) -> None:
        shutil.chown(path, USER, USER)


def main() -> int:
    work = Path(sys.argv[1])
    work.mkdir(mode=0o755, parents=True)
    host = LinuxHost(work)
    host.install()
    try:
        host.prepare()
        return host.scenarios()
    finally:
        run("systemctl", "stop", UNIT, check=False)


if __name__ == "__main__":
    sys.exit(main())
