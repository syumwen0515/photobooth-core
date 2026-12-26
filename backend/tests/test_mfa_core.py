"""兩步驟驗證的基礎：驗證碼、復原碼、主金鑰加密、受保護資料夾的實際權限、次數限制。"""
import json
import os
import subprocess
import time

import pytest

from app import auth, config, master_key, mfa_accounts, mfa_codes, mfa_limits, private_dir
from app.mfa_limits import RECOVERY, SETUP_CODE, TOTP
from mfa_helpers import enable

POSIX = os.name != "nt"
RFC_SECRET = b"12345678901234567890"


@pytest.fixture
def secrets_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    master_key.prepare()
    assert master_key.problem() is None
    return tmp_path / "private"


@pytest.fixture
def key_file(secrets_dir):
    return secrets_dir / config.MFA_KEY_FILE_NAME


# ── 驗證碼 ──

@pytest.mark.parametrize("now, expected", [
    (59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"), (1234567890, "89005924"),
    (2000000000, "69279037"), (20000000000, "65353130"),
])
def test_totp_matches_rfc_6238(now, expected):
    assert mfa_codes.totp_at(RFC_SECRET, mfa_codes.time_step(now)) == expected[-6:]


def test_only_the_neighbouring_time_steps_are_accepted():
    now = 1_700_000_000
    step = mfa_codes.time_step(now)
    accepted = [offset for offset in range(-3, 4)
                if mfa_codes.matching_step(RFC_SECRET, mfa_codes.totp_at(RFC_SECRET, step + offset), now) == step + offset]
    assert accepted == [-1, 0, 1]


@pytest.mark.parametrize("text, code", [
    ("123456", "123456"), (" 123 456 ", "123456"), ("12345", None), ("1234567", None), ("12345a", None), ("", None),
])
def test_totp_input_format(text, code):
    assert mfa_codes.normalize_totp(text) == code


# ── 復原碼 ──

def test_recovery_code_format_and_strength():
    alphabet = config.MFA_CODE_ALPHABET
    assert len(alphabet) == 32 == len(set(alphabet)) and not set(alphabet) & set("ILOU")
    codes = mfa_codes.new_recovery_codes()
    assert len(set(codes)) == 10 and all(len(code) == 10 and set(code) <= set(alphabet) for code in codes)
    records = [mfa_codes.hash_code(code) for code in codes[:3]]
    assert len({record["salt"] for record in records}) == 3
    assert all(record["iterations"] == 600_000 for record in records)
    assert not any(code in json.dumps(records) for code in codes)


def test_recovery_code_comparison_always_checks_every_code(monkeypatch):
    codes = mfa_codes.new_recovery_codes()
    records = [mfa_codes.hash_code(code) for code in codes]
    checked = []
    real = mfa_codes.matches
    monkeypatch.setattr(mfa_codes, "matches", lambda code, record: checked.append(record) or real(code, record))
    assert mfa_codes.matching_index(codes[0], records) == 0
    assert len(checked) == 10


@pytest.mark.parametrize("change", [str.lower, lambda code: f" {code[:5]}-{code[5:]} "])
def test_recovery_code_typing_is_forgiving(change):
    code = mfa_codes.new_code(10)
    assert mfa_codes.normalize_code(change(code), 10) == code


# ── 主金鑰 ──

def test_secret_is_encrypted_and_bound_to_the_account(secrets_dir):
    box = master_key.encrypt(b"totp-secret", "user-1")
    assert "totp-secret" not in json.dumps(box)
    assert master_key.encrypt(b"totp-secret", "user-1")["nonce"] != box["nonce"]
    assert master_key.decrypt(box, "user-1") == b"totp-secret"
    with pytest.raises(master_key.MasterKeyError):
        master_key.decrypt(box, "user-2")
    data = box["data"]
    with pytest.raises(master_key.MasterKeyError):
        master_key.decrypt({**box, "data": ("B" if data[0] == "A" else "A") + data[1:]}, "user-1")
    with pytest.raises(master_key.MasterKeyError, match="另一把主金鑰"):
        master_key.decrypt({**box, "key_id": "other"}, "user-1")


def test_restarting_keeps_the_same_key_and_removes_leftovers(secrets_dir, key_file):
    before = key_file.read_bytes()
    leftover = secrets_dir / ".new-abc"
    leftover.write_bytes(b"half")
    master_key.prepare()
    assert key_file.read_bytes() == before and not leftover.exists()


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b'{"version": 1, "key_id": "a", "key": "c2hvcnQ="}'])
def test_damaged_key_is_refused_and_never_replaced(key_file, content):
    key_file.write_bytes(content)
    master_key.prepare()
    assert "損壞" in master_key.problem()
    assert key_file.read_bytes() == content


def test_secrets_dir_cannot_be_inside_storage():
    result = subprocess.run(
        [os.sys.executable, "-c", "import app.config"], capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "MFA_SECRETS_DIR": str(config.STORAGE_DIR / "keys"), "PYTHONIOENCODING": "utf-8"}, check=False,
    )
    assert result.returncode != 0 and "MFA_SECRETS_DIR" in result.stderr


# ── 受保護資料夾：實際的檔案權限，不使用模擬 ──

@pytest.mark.skipif(not POSIX, reason="POSIX 權限")
class TestPosixPermissions:
    def test_created_with_strict_permissions_even_with_a_loose_umask(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "loose")
        old = os.umask(0)
        try:
            master_key.prepare()
        finally:
            os.umask(old)
        assert (tmp_path / "loose").stat().st_mode & 0o777 == 0o700
        assert {path.stat().st_mode & 0o777 for path in (tmp_path / "loose").iterdir()} == {0o600}

    @pytest.mark.parametrize("mode", [0o755, 0o750, 0o770])
    def test_loose_directory_is_refused_and_not_changed(self, secrets_dir, mode):
        secrets_dir.chmod(mode)
        master_key.prepare()
        assert f"{mode:04o}" in private_dir.problem()
        assert f"{mode:04o}" in master_key.problem()
        assert secrets_dir.stat().st_mode & 0o777 == mode

    @pytest.mark.parametrize("mode", [0o644, 0o640, 0o660])
    def test_loose_key_is_refused(self, key_file, mode):
        key_file.chmod(mode)
        assert f"{mode:04o}" in master_key.problem()

    def test_symlinks_are_refused(self, secrets_dir, key_file, tmp_path, monkeypatch):
        real = tmp_path / "elsewhere.json"
        key_file.rename(real)
        key_file.symlink_to(real)
        assert "連結" in master_key.problem()
        link = tmp_path / "link"
        link.symlink_to(secrets_dir, target_is_directory=True)
        monkeypatch.setattr(config, "MFA_SECRETS_DIR", link)
        assert "連結" in private_dir.problem()

    def test_hard_links_and_special_files_are_refused(self, key_file, tmp_path):
        os.link(key_file, tmp_path / "copy.json")
        assert "硬連結" in master_key.problem()
        key_file.unlink()
        key_file.mkdir(mode=0o600)
        assert "一般檔案" in master_key.problem()

    @pytest.mark.skipif(POSIX and os.geteuid() != 0, reason="改變擁有者需要 root；非 root 時由下一個測試以 sudo 執行")
    def test_other_owner_is_refused(self, secrets_dir, key_file):
        os.chown(key_file, 65534, -1)
        assert "屬於" in master_key.problem()
        os.chown(key_file, 0, -1)
        os.chown(secrets_dir, 65534, -1)
        assert "屬於" in private_dir.problem()

    @pytest.mark.skipif(POSIX and os.geteuid() == 0, reason="root 由上一個測試直接執行")
    def test_other_owner_is_refused_without_root(self, secrets_dir, key_file):
        if subprocess.run(["sudo", "-n", "true"], capture_output=True, check=False).returncode:
            pytest.skip("這台機器不能使用 sudo")
        subprocess.run(["sudo", "-n", "chown", "root", str(key_file)], check=True)
        assert master_key.problem() is not None
        subprocess.run(["sudo", "-n", "chown", "root", str(secrets_dir)], check=True)
        assert "屬於" in private_dir.problem()
        subprocess.run(["sudo", "-n", "chown", str(os.geteuid()), str(secrets_dir), str(key_file)], check=True)


@pytest.mark.skipif(POSIX, reason="Windows 權限")
class TestWindowsPermissions:
    def _icacls(self, path, *args):
        subprocess.run(["icacls", str(path), *args], check=True, capture_output=True)

    def test_created_with_only_the_allowed_accounts(self, secrets_dir, key_file):
        from app import windows_acl
        security = windows_acl.read(secrets_dir)
        assert not security.inherits
        allowed = {windows_acl.SYSTEM_SID, windows_acl.ADMINISTRATORS_SID, windows_acl.current_user_sid()}
        assert {sid for _, sid in security.entries} == allowed
        assert {sid for _, sid in windows_acl.read(key_file).entries} <= allowed

    def test_access_for_everyone_is_refused(self, secrets_dir, key_file):
        self._icacls(key_file, "/grant", "*S-1-1-0:R")
        assert master_key.problem() is not None and private_dir.problem() is None
        self._icacls(secrets_dir, "/grant", "*S-1-1-0:R")
        assert private_dir.problem() is not None

    def test_inherited_permissions_are_refused(self, secrets_dir):
        self._icacls(secrets_dir, "/inheritance:e")
        assert private_dir.problem() is not None

    def test_junction_and_hard_link_are_refused(self, secrets_dir, key_file, tmp_path, monkeypatch):
        os.link(key_file, tmp_path / "copy.json")
        assert "硬連結" in master_key.problem()
        junction = tmp_path / "junction"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(secrets_dir)], check=True, capture_output=True)
        monkeypatch.setattr(config, "MFA_SECRETS_DIR", junction)
        assert "連結" in private_dir.problem()


# ── 次數限制 ──

def test_each_kind_of_code_is_limited_separately():
    for _ in range(config.MFA_ATTEMPT_LIMIT):
        assert not mfa_limits.paused(TOTP, "id", "ip-1")
        mfa_limits.record_failure(TOTP, "id", "ip-1", "admin")
    assert mfa_limits.paused(TOTP, "id", "ip-1")
    assert not mfa_limits.paused(TOTP, "id", "ip-2")
    assert not mfa_limits.paused(TOTP, "other", "ip-1")
    assert not mfa_limits.paused(RECOVERY, "id", "ip-1")
    assert not mfa_limits.paused(SETUP_CODE, "id", "ip-1")


def test_changing_ip_does_not_help_guessing():
    for number in range(config.MFA_TOTP_ACCOUNT_LIMIT):
        mfa_limits.record_failure(TOTP, "id", f"ip-{number}", "admin")
    assert mfa_limits.paused(TOTP, "id", "never-seen")
    assert not mfa_limits.paused(RECOVERY, "id", "never-seen")
    assert [alert["name"] for alert in mfa_limits.alerts("admin")] == ["totp_paused"]
    assert mfa_limits.alerts("staff") == []


def test_success_does_not_erase_other_peoples_failures():
    for number in range(config.MFA_TOTP_ACCOUNT_LIMIT - 1):
        mfa_limits.record_failure(TOTP, "id", f"ip-{number}", "admin")
        mfa_limits.record_success(TOTP, "id", f"ip-{number}")
    mfa_limits.record_failure(TOTP, "id", "last", "admin")
    assert mfa_limits.paused(TOTP, "id", "new")


# ── 帳號層的核對 ──

@pytest.fixture
def staff(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json")
    auth.add_account("staff", "staff-password-1")
    secret = b"\x07" * 20
    monkeypatch.setattr(mfa_codes, "new_totp_secret", lambda: secret)
    _, codes = enable("staff")
    return auth.identity_of(auth.find_account("staff")), secret, codes


def _last_step():
    return auth.find_account("staff")["mfa"]["last_step"]


def test_code_used_for_setup_cannot_be_used_to_sign_in(staff):
    identity, secret, _ = staff
    with pytest.raises(mfa_accounts.MfaError) as refused:
        mfa_accounts.verify_totp(identity, mfa_codes.totp_at(secret, _last_step()), "ip")
    assert refused.value.reason == "used_code"
    assert "等待驗證器產生新的驗證碼" in str(refused.value) and "秒" not in str(refused.value)


def test_a_failed_check_never_changes_the_last_used_step(staff):
    identity, secret, _ = staff
    before = auth._ACCOUNTS_FILE.read_bytes()
    current = mfa_codes.totp_at(secret, _last_step())
    for wrong in ("000000" if current != "000000" else "111111", "abc", current):
        with pytest.raises(mfa_accounts.MfaError):
            mfa_accounts.verify_totp(identity, wrong, "ip")
    assert auth._ACCOUNTS_FILE.read_bytes() == before


def test_a_code_does_not_count_when_it_cannot_be_recorded(staff, monkeypatch):
    identity, secret, _ = staff
    code = mfa_codes.totp_at(secret, _last_step() + 1)

    def disk_full(*args):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(auth, "atomic_write_json", disk_full)
        with pytest.raises(OSError):
            mfa_accounts.verify_totp(identity, code, "ip")
    mfa_accounts.verify_totp(identity, code, "ip")  # 沒有寫入就沒有用掉


def test_wrong_server_clock_is_explained(staff, monkeypatch):
    identity, secret, _ = staff
    earlier = time.time() - 3600
    monkeypatch.setattr(mfa_accounts.time, "time", lambda: earlier)
    with pytest.raises(mfa_accounts.MfaError) as refused:
        mfa_accounts.verify_totp(identity, mfa_codes.totp_at(secret, mfa_codes.time_step(earlier)), "ip")
    assert refused.value.reason == "clock"


def test_recovery_code_works_once_and_without_the_master_key(staff):
    identity, secret, codes = staff
    (private_dir.path() / config.MFA_KEY_FILE_NAME).rename(private_dir.path() / "gone.json")
    try:
        with pytest.raises(mfa_accounts.MfaError) as refused:
            mfa_accounts.verify_totp(identity, mfa_codes.totp_at(secret, _last_step() + 1), "ip")
        assert refused.value.reason == "totp_unavailable"
        mfa_accounts.use_recovery_code(identity, codes[4].lower(), "ip")
        with pytest.raises(mfa_accounts.MfaError):
            mfa_accounts.use_recovery_code(identity, codes[4], "ip")
        assert mfa_accounts.recovery_codes_left("staff") == 9
        assert auth.is_current(identity)  # 使用復原碼不會讓其他登入失效
    finally:
        (private_dir.path() / "gone.json").rename(private_dir.path() / config.MFA_KEY_FILE_NAME)


@pytest.mark.parametrize("change", [
    lambda account: account.update(auth_version="1"), lambda account: account.update(auth_version=0),
    lambda account: account.update(mfa="off"), lambda account: account["mfa"].pop("secret"),
    lambda account: account["mfa"].update(last_step=None), lambda account: account["mfa"].update(recovery=[{}]),
])
def test_malformed_mfa_data_is_never_treated_as_mfa_off(staff, change):
    accounts = json.loads(auth._ACCOUNTS_FILE.read_text(encoding="utf-8"))
    change(accounts[0])
    auth._ACCOUNTS_FILE.write_text(json.dumps(accounts), encoding="utf-8")
    with pytest.raises(auth.AccountsUnavailableError):
        auth.authenticate("staff", "staff-password-1")
    with pytest.raises(auth.AccountsUnavailableError):
        mfa_accounts.is_enabled("staff")


def test_disabling_is_impossible_for_admin(staff):
    auth.add_account("admin", "admin-password-1")
    with pytest.raises(mfa_accounts.MfaError):
        mfa_accounts.disable(auth.identity_of(auth.find_account("admin")))
