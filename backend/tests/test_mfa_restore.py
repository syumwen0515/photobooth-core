"""還原備份時的 MFA：舊備份不能關閉現有的 MFA，也不能讓用過的復原碼、舊登入或授權碼重新生效。"""
import json
import shutil

import pytest

from app import account_lock, auth, backup, config, master_key, mfa_accounts, private_dir
from mfa_helpers import enable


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
