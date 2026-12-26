"""以真正的多個程序與真正的服務測試：檔案鎖、主金鑰建立、伺服器指令、WebSocket 撤銷、服務重開與客人功能的反應時間。"""
import io
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx2 as httpx
import pytest
from PIL import Image
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from app import account_lock, auth, config, master_key, mfa_accounts
from mfa_helpers import BACKEND, enable, fresh_totp, run_cli, run_python, totp

ADMIN, STAFF = "admin-password-1", "staff-password-1"


def _environment(root: Path) -> dict:
    return {
        **os.environ, "PB_TEST_STORAGE_DIR": str(root / "storage"), "MFA_SECRETS_DIR": str(root / "private"),
        "LOG_DIR": str(root / "logs"), "BACKUP_WORK_DIR": str(root / "backup_work"),
        "PB_INITIAL_ADMIN_PASSWORD": ADMIN, "SECURE_COOKIES": "false", "LOGIN_RATE_LIMIT": "100",
        "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
    }


@pytest.fixture
def host(tmp_path, monkeypatch):
    """這個測試程序與子程序使用同一組帳號檔與受保護資料夾。"""
    (tmp_path / "storage").mkdir()
    accounts = tmp_path / "storage" / "accounts.json"
    monkeypatch.setattr(config, "ACCOUNTS_FILE", accounts)
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", accounts)
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    master_key.prepare()
    auth.add_account("admin", ADMIN)
    auth.add_account("staff", STAFF)
    return _environment(tmp_path)


START = "import sys\nfrom app import auth, config\nauth.use_file(config.ACCOUNTS_FILE)\nprint('ready', flush=True)\nsys.stdin.readline()\n"


def _together(scripts, env):
    """每個程序都準備好之後才同時開始；回傳各自最後一行輸出。"""
    processes = [run_python(START + script, env) for script in scripts]
    for process in processes:
        assert process.stdout.readline().strip() == "ready", process.stderr.read()
    for process in processes:
        process.stdin.write("\n")
        process.stdin.flush()
    results = []
    for process in processes:
        output, errors = process.communicate(timeout=60)
        assert process.returncode == 0, errors
        results.append(output.strip().splitlines()[-1])
    return results


def test_processes_and_this_one_keep_each_others_changes(host):
    script = "for n in range(8): auth.add_account(f'p{}-{{n}}', 'long-password-1')\nprint('done')"
    threads = [threading.Thread(target=auth.add_account, args=(f"web-{n}", "long-password-1")) for n in range(8)]
    for thread in threads:
        thread.start()
    _together([script.format(1), script.format(2)], host)
    for thread in threads:
        thread.join()
    names = set(auth.get_accounts())
    assert names == {"admin", "staff"} | {f"p{p}-{n}" for p in (1, 2) for n in range(8)} | {f"web-{n}" for n in range(8)}


def test_one_code_is_accepted_by_only_one_process(host):
    secret, codes = enable("staff")
    code = fresh_totp("staff", secret)
    attempt = """
from app import mfa_accounts
try:
    mfa_accounts.{}(auth.identity_of(auth.find_account('staff')), {!r}, 'ip')
    print('accepted')
except mfa_accounts.MfaError as exc:
    print(exc.reason)
"""
    results = _together([attempt.format("verify_totp", code)] * 3, host)
    assert sorted(results) == ["accepted", "used_code", "used_code"]
    results = _together([attempt.format("use_recovery_code", codes[0])] * 2, host)
    assert sorted(results) == ["accepted", "wrong_code"]


def test_one_setup_code_is_accepted_by_only_one_process(host):
    code = mfa_accounts.create_setup_code()
    script = f"""
from app import mfa_accounts
try:
    mfa_accounts.use_setup_code(auth.identity_of(auth.find_account('admin')), {code!r}, 'ip')
    print('accepted')
except mfa_accounts.MfaError as exc:
    print(exc.reason)
"""
    assert sorted(_together([script] * 3, host)) == ["accepted", "no_setup_code", "no_setup_code"]


def test_starting_twice_creates_one_master_key(tmp_path):
    env = _environment(tmp_path)
    script = """
from app import master_key
master_key.prepare()
print(master_key.problem() or master_key._load().key_id)
"""
    keys = _together([script] * 4, env)
    assert len(set(keys)) == 1 and re.fullmatch(r"[0-9a-f]{16}", keys[0])
    assert not [path for path in (tmp_path / "private").iterdir() if path.name.startswith(".new-")]


def test_killed_process_releases_the_lock_and_leaves_no_partial_key(tmp_path, monkeypatch):
    env = _environment(tmp_path)
    process = run_python("""
import os, time
from app import master_key, private_dir
real = private_dir._write_temp
def stop_halfway(content, dir_fd):
    real(content[:10], dir_fd)
    print('halfway', flush=True)
    time.sleep(60)
private_dir._write_temp = stop_halfway
master_key.prepare()
""", env)
    assert process.stdout.readline().strip() == "halfway"
    process.kill()
    process.communicate()
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    assert not (tmp_path / "private" / config.MFA_KEY_FILE_NAME).exists()
    master_key.prepare()
    assert master_key.problem() is None
    assert not [path for path in (tmp_path / "private").iterdir() if path.name.startswith(".new-")]


def test_lock_held_elsewhere_refuses_instead_of_writing(host, monkeypatch):
    monkeypatch.setattr(config, "ACCOUNT_LOCK_TIMEOUT_SECONDS", 0.5)
    process = run_python("from app import account_lock\nwith account_lock.hold():\n    print('held', flush=True)\n    input()", host)
    assert process.stdout.readline().strip() == "held"
    before = config.ACCOUNTS_FILE.read_bytes()
    with pytest.raises(account_lock.AccountLockError):
        auth.change_password("staff", "another-password-1")
    assert config.ACCOUNTS_FILE.read_bytes() == before
    process.communicate("\n", timeout=30)
    assert auth.change_password("staff", "another-password-1")[0]


def test_restore_and_server_reset_at_the_same_time(host, tmp_path):
    """不論先後，結果都是其中一種完整的狀態：admin 的重設不會被還原蓋掉一半。"""
    from app import backup
    enable("staff")
    archive = tmp_path / "b.zip"
    backup.create_backup(archive, config.ACCOUNTS_FILE.parent)
    version = auth.find_account("staff")["auth_version"]
    restore = f"from pathlib import Path\nfrom app import backup\nbackup.restore_backup(Path({str(archive)!r}), config.STORAGE_DIR)\nprint('done')"
    reset = "from app import mfa_accounts\nmfa_accounts.reset_from_server('staff')\nprint('done')"
    assert _together([restore, reset], host) == ["done", "done"]
    account = auth.find_account("staff")
    assert not account.get("mfa") and account["auth_version"] == version + 2


# ── 伺服器指令 ──

def test_cli_setup_code_and_check(host):
    result = run_cli("mfa-setup-code", env=host)
    code = re.search(r"授權碼：([0-9A-Z-]+)", result.stdout)[1]
    assert result.returncode == 0 and len(code.replace("-", "")) == 12
    mfa_accounts.use_setup_code(auth.identity_of(auth.find_account("admin")), code, "ip")
    enable("admin")
    refused = run_cli("mfa-setup-code", env=host)
    assert refused.returncode == 1 and "reset-mfa" in refused.stderr
    check = run_cli("mfa-check", env=host)
    assert check.returncode == 0 and "有問題" not in check.stdout
    key = json.loads((config.MFA_SECRETS_DIR / config.MFA_KEY_FILE_NAME).read_text(encoding="utf-8"))["key"]
    assert key not in check.stdout


def test_cli_reset_revokes_and_issues_a_setup_code_for_admin(host):
    enable("admin")
    session = auth.create_session("admin")
    assert "授權碼：" in run_cli("reset-mfa", "admin", env=host).stdout
    assert auth.validate_session(session) is None and not mfa_accounts.is_enabled("admin")
    enable("staff")
    assert "授權碼" not in run_cli("reset-mfa", "staff", env=host).stdout
    assert run_cli("reset-mfa", "nobody", env=host).returncode == 1


def test_cli_never_creates_files(tmp_path):
    env = _environment(tmp_path)
    for command in (["mfa-check"], ["mfa-setup-code"], ["reset-mfa", "admin"]):
        assert run_cli(*command, env=env).returncode == 1
    assert not (tmp_path / "private").exists() and not (tmp_path / "storage" / "accounts.json").exists()


@pytest.mark.skipif(os.name == "nt" or os.geteuid() != 0, reason="需要 root 才能改變檔案擁有者")
def test_cli_refuses_to_run_as_another_user(host):
    os.chown(config.ACCOUNTS_FILE, 65534, -1)
    before = config.ACCOUNTS_FILE.read_bytes()
    result = run_cli("reset-mfa", "admin", env=host)
    assert result.returncode == 1 and "sudo -u" in result.stderr
    assert config.ACCOUNTS_FILE.read_bytes() == before


# ── 真正的服務 ──

@contextmanager
def _server(root: Path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log = open(root / "server.log", "ab")
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--no-proxy-headers", "--host", "127.0.0.1", "--port", str(port)],
        cwd=BACKEND, env=_environment(root), stdout=log, stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                httpx.get(f"{url}/health/live", timeout=2)
                break
            except httpx.TransportError:
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail((root / "server.log").read_text(encoding="utf-8", errors="replace")[-3000:])
                time.sleep(0.1)
        yield url
    finally:
        process.terminate()
        process.wait(timeout=20)
        log.close()


def _post(client, path, **body):
    return client.post(path, json=body, headers={"X-CSRF-Token": client.get("/api/auth/csrf").json()["token"]})


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def _photo() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (640, 480), "teal").save(buffer, "JPEG")
    return buffer.getvalue()


def test_whole_life_on_a_real_server(tmp_path, monkeypatch):
    env = _environment(tmp_path)
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / "storage" / "accounts.json")
    with _server(tmp_path) as url, httpx.Client(base_url=url, timeout=30) as admin:
        # 首次設定：授權碼由另一個程序的指令產生，不需要停止服務
        assert _ok(_post(admin, "/api/auth/login", username="admin", password=ADMIN))["mfa"] == "setup_code"
        code = re.search(r"授權碼：([0-9A-Z-]+)", run_cli("mfa-setup-code", env=env).stdout)[1]
        _ok(_post(admin, "/api/auth/mfa/setup-code", code=code))
        secret = _ok(_post(admin, "/api/auth/mfa/setup"))["secret"]
        used = totp(secret)
        recovery = _ok(_post(admin, "/api/auth/mfa/setup/confirm", code=used))["recovery_codes"]
        # 登入（含首次設定）不算再次驗證，剛才用過的驗證碼也不能再用
        refused = _post(admin, "/api/admin/accounts", username="staff", password=STAFF)
        assert (refused.status_code, refused.json()["reason"]) == (403, "step_up_required")
        reused = _post(admin, "/api/admin/step-up", scope="accounts", password=ADMIN, code=used)
        assert (reused.status_code, reused.json()["reason"]) == (403, "used_code")
        _ok(_post(admin, "/api/admin/step-up", scope="accounts", password=ADMIN, code=fresh_totp("admin", secret)))
        _ok(_post(admin, "/api/admin/accounts", username="staff", password=STAFF))
        token = admin.get("/api/auth/csrf").json()["token"]
        photo = _ok(admin.post("/api/admin/upload-incoming", files={"file": ("a.jpg", _photo(), "image/jpeg")},
                               headers={"X-CSRF-Token": token}))

        # 閒置的 WebSocket：另一個程序重設後 5 秒內關閉
        with httpx.Client(base_url=url, timeout=30) as staff:
            _ok(_post(staff, "/api/auth/login", username="staff", password=STAFF))
            session = staff.cookies["pb_session"]
            with connect(url.replace("http", "ws") + "/ws/photos", additional_headers={"Cookie": f"pb_session={session}"}) as ws:
                assert run_cli("reset-mfa", "staff", env=env).returncode == 0
                started = time.monotonic()
                with pytest.raises(ConnectionClosed) as closed:
                    ws.recv(timeout=5)
                assert closed.value.rcvd.code == 1008 and time.monotonic() - started < 5
            assert staff.get("/api/auth/me").status_code == 401

        # 核對復原碼期間，取件、自拍頁與即時連線照常
        def timings(count):
            result = []
            with httpx.Client(base_url=url, timeout=30) as guest:
                for _ in range(count):
                    for path in (f"/api/photo/{photo['code']}", "/app"):
                        begin = time.monotonic()
                        assert guest.get(path).status_code == 200
                        result.append(time.monotonic() - begin)
            return result

        statuses = []

        def guess(number):
            with httpx.Client(base_url=url, timeout=30) as attacker:
                _post(attacker, "/api/auth/login", username="admin", password=ADMIN)
                statuses.append(_post(attacker, "/api/auth/mfa/verify", recovery_code="0" * 9 + str(number)).status_code)

        quiet = statistics.median(timings(10))
        threads = [threading.Thread(target=guess, args=(number,)) for number in range(4)]
        for thread in threads:
            thread.start()
        busy = timings(25)
        with connect(url.replace("http", "ws") + "/ws/photos",
                     additional_headers={"Cookie": f"pb_session={admin.cookies['pb_session']}"}) as ws:
            _ok(admin.post("/api/admin/upload-incoming", files={"file": ("b.jpg", _photo(), "image/jpeg")},
                           headers={"X-CSRF-Token": token}))
            assert json.loads(ws.recv(timeout=5))["type"] == "new_incoming"
        for thread in threads:
            thread.join()
        assert statuses == [403] * 4
        print(f"客人請求的中位數：平常 {quiet * 1000:.0f} ms，核對復原碼期間 {statistics.median(busy) * 1000:.0f} ms，最久 {max(busy) * 1000:.0f} ms")
        assert max(busy) < 1.0  # 核對一次復原碼約需 1 秒以上；占住事件迴圈的話一定超過

        # 主金鑰壞掉：客人功能照常，驗證碼停用但不會略過
        key = tmp_path / "private" / config.MFA_KEY_FILE_NAME
        original = key.read_bytes()
        key.write_bytes(b"broken")
        assert len(timings(1)) == 2
        incoming = tmp_path / "storage" / "incoming" / "camera.jpg"
        incoming.write_bytes(_photo())
        deadline = time.monotonic() + 10
        while admin.get("/api/admin/incoming", params={"q": "camera"}).json()["count"] != 1:
            assert time.monotonic() < deadline, "相機收件停止了"
            time.sleep(0.2)
        key.write_bytes(original)

    # 服務重開：用過的驗證碼仍然不能再用，復原碼仍可用
    with _server(tmp_path) as url, httpx.Client(base_url=url, timeout=30) as admin:
        assert _ok(_post(admin, "/api/auth/login", username="admin", password=ADMIN))["mfa"] == "code"
        assert _post(admin, "/api/auth/mfa/verify", code=used).status_code == 403
        assert _ok(_post(admin, "/api/auth/mfa/verify", recovery_code=recovery[0]))["used_recovery_code"]
        written = (tmp_path / "logs" / "photobooth.log").read_text(encoding="utf-8")
        written += (tmp_path / "logs" / "audit.log").read_text(encoding="utf-8")
        written += (tmp_path / "server.log").read_text(encoding="utf-8", errors="replace")
        assert "以指令重設 staff" in written
        for value in (secret, code, used, *recovery):
            assert value not in written


