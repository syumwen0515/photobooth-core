"""還原備份時的 MFA：舊備份不能關閉現有的 MFA，也不能讓用過的復原碼、舊登入或授權碼重新生效。"""
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import account_lock, auth, backup, config, master_key, mfa_accounts, private_dir
from mfa_helpers import enable, run_cli, run_python
from race_helpers import Gate, interrupt


REAL_ITERATIONS = config.MFA_CODE_HASH_ITERATIONS


def _account(name, user_id=None, mfa=None, version=1, password="old"):
    account = {"username": name, "password_hash": password, "salt": "s", "algo": "pbkdf2"}
    if user_id:
        account.update(user_id=user_id, auth_version=version)
    if mfa:
        account["mfa"] = {"secret": {"tag": mfa}, "last_step": 5, "recovery": []}
    return account


def _merge(current, restored):
    merged, = auth.merge_restored_accounts([current] if current else [], [restored])
    return merged, (merged.get("mfa") or {}).get("secret", {}).get("tag")


@pytest.mark.parametrize("current, restored, mfa, user_id", [
    (_account("a", "1", "now"), _account("a", "1"), "now", "1"),                    # 舊備份還沒開啟
    (_account("a", "1"), _account("a", "1", "backup"), None, "1"),                   # 之後已關閉
    (_account("a", "1", "now"), _account("a", "1", "backup"), "now", "1"),
    (_account("a", "1", "now"), _account("a"), "now", "1"),                          # 備份沒有 user_id
    (_account("admin", "1", "now"), _account("admin", "2", "backup"), "now", "1"),   # 換主機後的 admin
    (_account("admin", "1"), _account("admin", "2", "backup"), "backup", "2"),
    (_account("a", "1", "now"), _account("a", "2", "backup"), "backup", "2"),        # 同名的另一個子帳號
    (_account("a", "1", "now"), _account("a", "2"), None, "2"),
    (None, _account("a", "2", "backup"), "backup", "2"),
])
def test_which_mfa_is_kept(current, restored, mfa, user_id):
    current, restored = json.loads(json.dumps([current, restored]))
    merged, tag = _merge(current, restored)
    assert (tag, merged["user_id"]) == (mfa, user_id)
    assert merged["password_hash"] == restored["password_hash"]
    assert merged["auth_version"] > max(item.get("auth_version", 1) for item in (current, restored) if item)


def test_version_is_always_newer_than_both_sides():
    for now, then in ((7, 3), (3, 7)):
        merged, _ = _merge(_account("a", "1", version=now), _account("a", "1", version=then))
        assert merged["auth_version"] == 8


@pytest.fixture
def host(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setattr(config, "ACCOUNTS_FILE", storage / "accounts.json")
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", storage / "accounts.json")
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    monkeypatch.setattr(config, "MFA_CODE_HASH_ITERATIONS", 1000)
    master_key.prepare()
    auth.add_account("admin", "admin-password-1")
    auth.add_account("staff", "staff-password-1")
    return storage


def _identity(name):
    return auth.identity_of(auth.find_account(name))


@pytest.mark.parametrize("include_sensitive", [True, False])
def test_used_recovery_code_and_old_sessions_stay_dead_after_restore(host, tmp_path, include_sensitive):
    _, codes = enable("admin")
    archive = tmp_path / "old.zip"
    backup.create_backup(archive, host, include_sensitive=include_sensitive)
    mfa_accounts.use_recovery_code(_identity("admin"), codes[0], "ip")
    session = auth.create_session("staff")
    before = _identity("admin")

    backup.restore_backup(archive, host)
    assert not auth.is_current(before)
    assert auth.validate_session(session) is None  # 不靠清除記憶體，版本已經不同
    assert mfa_accounts.recovery_codes_left("admin") == 9
    with pytest.raises(mfa_accounts.MfaError):
        mfa_accounts.use_recovery_code(_identity("admin"), codes[0], "ip")
    mfa_accounts.use_recovery_code(_identity("admin"), codes[1], "ip")


def test_restore_voids_the_setup_code(host, tmp_path):
    archive = tmp_path / "old.zip"
    backup.create_backup(archive, host)
    mfa_accounts.create_setup_code()
    backup.restore_backup(archive, host)
    assert not (private_dir.path() / config.MFA_SETUP_CODE_FILE_NAME).exists()


def test_master_key_is_never_in_a_backup(host, tmp_path):
    enable("admin")
    archive = tmp_path / "b.zip"
    backup.create_backup(archive, host)
    import zipfile
    with zipfile.ZipFile(archive) as content:
        assert not any("mfa" in name or "secret" in name or "lock" in name for name in content.namelist())
        key = json.loads((private_dir.path() / config.MFA_KEY_FILE_NAME).read_text(encoding="utf-8"))["key"]
        assert not any(key.encode() in content.read(name) for name in content.namelist())


def test_new_host_without_the_key_accepts_only_recovery_codes(host, tmp_path, monkeypatch):
    _, codes = enable("admin")
    archive = tmp_path / "b.zip"
    backup.create_backup(archive, host)
    shutil.rmtree(host)
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "new-host")
    backup.restore_backup(archive, host)  # 新主機先還原、再啟動服務：這時還沒有受保護資料夾
    assert not (tmp_path / "new-host").exists()
    master_key.prepare()
    with pytest.raises(mfa_accounts.MfaError) as refused:
        mfa_accounts.verify_totp(_identity("admin"), "123456", "ip")
    assert refused.value.reason == "totp_unavailable"
    mfa_accounts.use_recovery_code(_identity("admin"), codes[0], "ip")


def test_restore_waits_for_the_account_lock_or_changes_nothing(host, tmp_path, monkeypatch):
    archive = tmp_path / "b.zip"
    backup.create_backup(archive, host)
    auth.change_password("staff", "another-password-1")
    before = (host / "accounts.json").read_bytes()
    monkeypatch.setattr(config, "ACCOUNT_LOCK_TIMEOUT_SECONDS", 0.2)
    with account_lock.hold(), pytest.raises(ValueError, match="沒有還原"):
        backup.restore_backup(archive, host)
    assert (host / "accounts.json").read_bytes() == before
    assert not list(tmp_path.glob(".storage-*"))


def test_unreadable_current_accounts_are_replaced_by_the_backup(host, tmp_path):
    enable("admin")
    archive = tmp_path / "b.zip"
    backup.create_backup(archive, host)
    (host / "accounts.json").write_bytes(b"{")
    backup.restore_backup(archive, host)
    assert mfa_accounts.is_enabled("admin")


def test_accounts_from_before_mfa_are_completed_and_keep_working(host):
    path = host / "accounts.json"
    accounts = json.loads(path.read_text(encoding="utf-8"))
    for account in accounts:
        del account["user_id"], account["auth_version"]
    path.write_text(json.dumps(accounts), encoding="utf-8")
    auth.init(path)
    updated = json.loads(path.read_text(encoding="utf-8"))
    assert len({account["user_id"] for account in updated}) == 2
    assert [account["auth_version"] for account in updated] == [1, 1]
    assert [account["password_hash"] for account in updated] == [account["password_hash"] for account in accounts]
    assert auth.authenticate("staff", "staff-password-1") and not mfa_accounts.is_enabled("staff")
    before = path.read_bytes()
    auth.init(path)
    assert path.read_bytes() == before


# ── 還原與其他變更同時發生 ──

def _restore(archive, host):
    return lambda: backup.restore_backup(archive, host)


def _reset_with_cli(host):
    env = {**os.environ, "PB_TEST_STORAGE_DIR": str(host), "MFA_SECRETS_DIR": str(config.MFA_SECRETS_DIR),
           "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    result = run_cli("reset-mfa", "staff", env=env)  # 真正的另一個程序
    assert result.returncode == 0, result.stderr


@pytest.fixture
def concurrent(host, tmp_path, monkeypatch):
    """名稱 → (還原期間的變更, 還原後必須成立的事)。備份建立後、還原前，帳號沒有其他改變。"""
    monkeypatch.setattr(config, "MFA_CODE_HASH_ITERATIONS", REAL_ITERATIONS)  # 指令是另一個程序，只接受正式強度
    _, codes = enable("staff")
    auth.add_account("leaving", "leaving-password-1")
    archive = tmp_path / "partial.zip"
    backup.create_backup(archive, host, include_sensitive=False)
    changes = {
        "password": (lambda: auth.change_password("staff", "changed-password-1"),
                     lambda: auth.verify_credentials("staff", "changed-password-1")
                     and not auth.verify_credentials("staff", "staff-password-1")),
        "add": (lambda: auth.add_account("new", "new-password-1"), lambda: "new" in auth.get_accounts()),
        "delete": (lambda: auth.delete_account("leaving"), lambda: "leaving" not in auth.get_accounts()),
        "cli-reset": (lambda: _reset_with_cli(host), lambda: not mfa_accounts.is_enabled("staff")),
        "recovery-code": (lambda: mfa_accounts.use_recovery_code(_identity("staff"), codes[0], "ip"),
                          lambda: mfa_accounts.recovery_codes_left("staff") == 9),
    }
    return archive, changes


CHANGES = pytest.mark.parametrize("change", ["password", "add", "delete", "cli-reset", "recovery-code"])


@CHANGES
def test_change_finished_before_the_restore_gets_the_lock_is_kept(host, concurrent, monkeypatch, change):
    archive, changes = concurrent
    act, kept = changes[change]
    admin_password = auth.find_account("admin")["password_hash"]
    interrupt(Gate(monkeypatch, account_lock, "acquire"), _restore(archive, host), act)
    assert kept() and auth.find_account("admin")["password_hash"] == admin_password


@CHANGES
def test_change_started_during_the_restore_waits_and_is_kept(host, concurrent, monkeypatch, change):
    """帳號已經複製、還沒替換：變更要等還原完成，並寫進還原後的檔案。"""
    archive, changes = concurrent
    act, kept = changes[change]
    with ThreadPoolExecutor(1) as pool:
        started = []

        def meanwhile():
            started.append(pool.submit(act))
            with pytest.raises(TimeoutError):
                started[0].result(3 if change == "cli-reset" else 0.5)  # 還原持有鎖，變更不可能完成（指令啟動較久）

        interrupt(Gate(monkeypatch, backup, "_swap_storage"), _restore(archive, host), meanwhile)
        if change == "recovery-code":  # 還原讓帳號版本改變，舊的登入途中不能再用掉復原碼
            with pytest.raises(auth.SessionRevokedError):
                started[0].result(30)
            act()
        else:
            started[0].result(30)
    assert kept()


def test_code_used_during_a_full_restore_stays_used(host, tmp_path, monkeypatch):
    _, codes = enable("staff")
    archive = tmp_path / "full.zip"
    backup.create_backup(archive, host)
    interrupt(Gate(monkeypatch, account_lock, "acquire"), _restore(archive, host),
              lambda: mfa_accounts.use_recovery_code(_identity("staff"), codes[0], "ip"))
    with pytest.raises(mfa_accounts.MfaError):
        mfa_accounts.use_recovery_code(_identity("staff"), codes[0], "ip")
    assert mfa_accounts.recovery_codes_left("staff") == 9


def test_credentials_saved_while_the_restore_waits_are_kept(host, tmp_path, monkeypatch):
    """LINE 等憑證與帳號在同一個鎖內複製。"""
    line = host / config.LINE_CONFIG_FILE.name
    line.write_text('{"channel_secret": "old"}', encoding="utf-8")
    archive = tmp_path / "partial.zip"
    backup.create_backup(archive, host, include_sensitive=False)
    interrupt(Gate(monkeypatch, account_lock, "acquire"), _restore(archive, host),
              lambda: line.write_text('{"channel_secret": "new"}', encoding="utf-8"))
    assert "new" in line.read_text(encoding="utf-8")


# ── 還原與第一次啟動同時發生：受保護資料夾還不存在，沒有帳號鎖可用 ──

@pytest.fixture
def before_first_start(host, tmp_path, monkeypatch):
    """從舊版更新、新版還沒啟動過的主機，和不含帳號的備份；回傳 (備份, 執行首次啟動並改帳號的函式)。"""
    path = host / "accounts.json"
    accounts = json.loads(path.read_text(encoding="utf-8"))
    for account in accounts:
        del account["user_id"], account["auth_version"]
    path.write_text(json.dumps(accounts), encoding="utf-8")
    archive = tmp_path / "partial.zip"
    backup.create_backup(archive, host, include_sensitive=False)
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "first-start")

    def first_start():
        env = {**os.environ, "PB_TEST_STORAGE_DIR": str(host), "MFA_SECRETS_DIR": str(tmp_path / "first-start"),
               "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        process = run_python(
            "from app import auth, config, master_key\nprint('starting', flush=True)\n"
            "master_key.prepare()\nauth.init(config.ACCOUNTS_FILE)\nauth.add_account('new', 'new-password-1')", env,
        )
        assert process.stdout.readline().strip() == "starting", process.stderr.read()
        return process

    return archive, first_start


def _finished(process):
    _, errors = process.communicate(timeout=30)
    assert process.returncode == 0, errors


def _nothing_left_behind(tmp_path):
    assert not [path.name for path in tmp_path.iterdir() if path.name.endswith(config.MFA_CREATION_LOCK_SUFFIX)]


def test_first_start_waits_for_a_running_restore(host, before_first_start, tmp_path, monkeypatch):
    """帳號已經複製、還沒替換時服務第一次啟動：等還原完成才建立資料夾，之後的變更不會遺失。"""
    archive, first_start = before_first_start
    started = []

    def meanwhile():
        started.append(first_start())
        with pytest.raises(subprocess.TimeoutExpired):
            started[0].wait(1.5)
        assert not private_dir.exists()

    interrupt(Gate(monkeypatch, backup, "_swap_storage"), _restore(archive, host), meanwhile)
    _finished(started[0])
    assert {"admin", "staff", "new"} <= set(auth.get_accounts())
    assert private_dir.problem() is None and master_key.problem() is None
    _nothing_left_behind(tmp_path)


def test_first_start_finished_before_the_restore_continues_is_kept(host, before_first_start, monkeypatch):
    """還原發現沒有資料夾、還沒取得互斥時服務啟動完成：還原要改用帳號鎖，並保留新的變更。"""
    archive, first_start = before_first_start
    acquire = Gate(monkeypatch, account_lock, "hold_creation")
    normal_lock = []
    real = account_lock.acquire
    monkeypatch.setattr(account_lock, "acquire", lambda timeout=None: normal_lock.append(1) or real(timeout))
    interrupt(acquire, _restore(archive, host), lambda: _finished(first_start()))
    assert normal_lock and {"admin", "staff", "new"} <= set(auth.get_accounts())


def test_neither_side_continues_when_the_other_does_not_finish(host, before_first_start, monkeypatch):
    archive, _ = before_first_start
    before = (host / "accounts.json").read_bytes()
    monkeypatch.setattr(config, "ACCOUNT_LOCK_TIMEOUT_SECONDS", 0.3)
    with account_lock.hold_creation():
        with pytest.raises(ValueError, match="沒有還原"):
            backup.restore_backup(archive, host)
        master_key.prepare()
        assert master_key.startup_problem() and not private_dir.exists()
        with pytest.raises(private_dir.PrivateDirError):
            auth.add_account("new", "new-password-1")
    assert (host / "accounts.json").read_bytes() == before
    master_key.prepare()
    assert master_key.startup_problem() is None


@pytest.mark.parametrize("damaged", [False, True])
def test_restore_refuses_when_the_folder_of_a_used_host_is_missing(host, tmp_path, monkeypatch, damaged):
    """指令沒有帶上服務的 MFA_SECRETS_DIR 時，不能當成新主機而略過服務正在使用的鎖。"""
    archive = tmp_path / "b.zip"
    backup.create_backup(archive, host)
    if damaged:
        (host / "accounts.json").write_bytes(b"{")
    before = (host / "accounts.json").read_bytes()
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="MFA_SECRETS_DIR"):
        backup.restore_backup(archive, host)
    assert (host / "accounts.json").read_bytes() == before and not private_dir.exists()


def test_restore_refuses_when_the_folder_cannot_be_created_safely(host, before_first_start, tmp_path, monkeypatch):
    archive, _ = before_first_start
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "missing" / "private")
    with pytest.raises(ValueError, match="上一層資料夾不存在"):
        backup.restore_backup(archive, host)
