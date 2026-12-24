import os

import pytest

from app import auth, photo_stats

# 測試比對的是原始碼；送給瀏覽器的壓縮版由 test_page_minify.py 與 e2e/ 檢查
os.environ["RELOAD_ADMIN_HTML"] = "true"


@pytest.fixture(autouse=True)
def _isolated_initial_password_file(tmp_path, monkeypatch):
    """測試產生的初次 admin 密碼不寫進專案目錄。"""
    monkeypatch.setattr(auth, "INITIAL_ADMIN_PASSWORD_FILE", tmp_path / "initial-admin-password.txt")


@pytest.fixture(autouse=True)
def _isolated_photo_stats(monkeypatch):
    """測試拍的照片不計入專案目錄裡的活動統計。"""
    monkeypatch.setattr(photo_stats, "_cache", photo_stats._empty())
    monkeypatch.setattr(photo_stats, "_save", lambda: None)
