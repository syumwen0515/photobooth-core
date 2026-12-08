import pytest

from app import auth


@pytest.fixture(autouse=True)
def _isolated_initial_password_file(tmp_path, monkeypatch):
    """測試產生的初次 admin 密碼不寫進專案目錄。"""
    monkeypatch.setattr(auth, "INITIAL_ADMIN_PASSWORD_FILE", tmp_path / "initial-admin-password.txt")
