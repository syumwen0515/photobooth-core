import atexit
import os
import shutil
import tempfile
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
# app.config 一載入就決定資料夾位置並建立帳號檔，所以必須在 import app 之前改到暫存資料夾
_test_root = Path(tempfile.mkdtemp(prefix="photobooth-tests-")).resolve()
atexit.register(shutil.rmtree, _test_root, ignore_errors=True)
os.environ["PB_TEST_STORAGE_DIR"] = str(_test_root / "storage")
os.environ["LOG_DIR"] = str(_test_root / "logs")
os.environ["BACKUP_WORK_DIR"] = str(_test_root / "backup_work")
os.environ["MFA_SECRETS_DIR"] = str(_test_root / "secrets")
# 測試比對的是原始碼；送給瀏覽器的壓縮版由 test_page_minify.py 與 e2e/ 檢查
os.environ["RELOAD_ADMIN_HTML"] = "true"

from app import (  # noqa: E402
    auth, config, intake_gate, master_key, mfa_limits, mfa_tickets, photo_stats, pickup_access, pickup_arrivals, pickup_clock,
    pickup_codes, pickup_data, pickup_records,
)

config.create_storage_dirs()  # 正式環境由服務啟動時建立；多數測試不經過完整的啟動


def _project_data() -> dict:
    """專案目錄裡的執行期資料：檔案路徑 → (大小, 修改時間)。"""
    return {
        path: (path.stat().st_size, path.stat().st_mtime_ns)
        for name in ("storage", "logs", "backup_work")
        for path in (BACKEND / name).rglob("*") if path.is_file()
    } | {BACKEND / name: None for name in ("storage", "logs", "backup_work") if (BACKEND / name).exists()}


@pytest.fixture(autouse=True, scope="session")
def _project_data_untouched():
    """測試不得在專案目錄留下帳號、照片或日誌：留下的隨機密碼帳號會讓之後的正式啟動無法登入。"""
    before = _project_data()
    yield
    assert _project_data() == before, "測試改動了專案目錄裡的 storage、logs 或 backup_work"


@pytest.fixture(autouse=True)
def _isolated_initial_password_file(tmp_path, monkeypatch):
    """每個測試各自使用自己的初次 admin 密碼檔。"""
    monkeypatch.setattr(auth, "INITIAL_ADMIN_PASSWORD_FILE", tmp_path / "initial-admin-password.txt")


@pytest.fixture(autouse=True)
def _isolated_photo_stats(monkeypatch):
    """測試拍的照片不計入其他測試看到的活動統計。"""
    monkeypatch.setattr(photo_stats, "_cache", photo_stats._empty())
    monkeypatch.setattr(photo_stats, "_save", lambda: None)


@pytest.fixture(autouse=True)
def _mfa_state():
    """服務啟動時會準備好的主金鑰資料夾；次數限制與登入途中的憑證不帶到下一個測試。"""
    master_key.prepare()
    yield
    mfa_limits.clear()
    mfa_tickets.clear()


@pytest.fixture(autouse=True)
def _sessions_have_accounts(tmp_path, monkeypatch):
    """測試直接以名稱建立登入時，先補上帳號：正式程式不接受沒有帳號的登入，這裡不能因此放寬檢查。"""
    if auth._ACCOUNTS_FILE is None or not auth._ACCOUNTS_FILE.parent.is_dir():
        monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / "accounts.json")
    create_session = auth.create_session

    def with_account(identity, **options):
        if isinstance(identity, str):
            with auth.edit_accounts() as edit:
                if edit.find(identity) is None:
                    edit.accounts.append({"username": identity, "password_hash": "-", "salt": "-", "algo": "pbkdf2"})
                    edit.save()
        return create_session(identity, **options)

    monkeypatch.setattr(auth, "create_session", with_account)


@pytest.fixture(autouse=True)
def _pickup_records(_mfa_state, monkeypatch):
    """每個測試從沒有取件授權的狀態開始。

    許多測試直接把取件碼放進 pickup_codes 的查表，代表「這張照片有正常的取件碼」。正式程式不採信查表，只看授權資料，
    所以這裡替那些碼補上授權；正式程式的判斷不因此放寬，沒有授權的碼由 test_pickup_access.py 直接檢查。
    """
    def remove_files():
        for path in (config.PICKUP_ACCESS_FILE, *(config.MFA_SECRETS_DIR / name for name in (
                config.PICKUP_GUARD_FILE_NAME, config.PICKUP_LEDGER_FILE_NAME, config.PICKUP_CLOCK_FILE_NAME, config.PICKUP_ARRIVALS_FILE_NAME))):
            path.unlink(missing_ok=True)

    remove_files()
    for name, value in (("_data", pickup_data.Data(intake=dict(pickup_data.UNLIMITED_POLICY))), ("_guard", None),
                        ("_ledger", pickup_records.Ledger.new(complete=True)), ("_problem", None), ("_unsaved", False), ("_unrecorded", []),
                        ("_private_dir_lost", False)):
        monkeypatch.setattr(pickup_access, name, value)
    for name in ("_base", "_saved", "_saved_at"):
        monkeypatch.setattr(pickup_clock, name, None)
    monkeypatch.setattr(pickup_arrivals, "_waiting", {})
    monkeypatch.setattr(intake_gate, "_closed", False)
    locate = pickup_access.locate

    def with_grant(code):
        name = pickup_codes.code_to_file.get(code)
        if name and code not in pickup_access._data.by_code:
            info = pickup_access._file_info(name)
            pickup_access._data.add(pickup_data.new_photo(name, info, None, 0),
                                    pickup_data.new_grant(pickup_data.new_id(), code, session_id=pickup_data.UNLIMITED))
        return locate(code)

    monkeypatch.setattr(pickup_access, "locate", with_grant)
    yield
    remove_files()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    """RISK-19：全部通過卻回傳 1 時，紀錄要看得出 pytest 自己的結論。"""
    if exitstatus:
        print(f"\npytest session: exit status {int(exitstatus)}, {session.testsfailed} failed of {session.testscollected}", flush=True)
