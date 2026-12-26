"""備份與還原：重複下載、手動刪除、上傳驗證、空間與期限提示，最後真的還原一次。

自己啟動一份服務：還原會取代所有資料並登出所有人，不能和其他測試共用。
"""

import re
import time

import pytest
from conftest import ADMIN_PASSWORD, log_in, photo_file, run_server
from playwright.sync_api import expect


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with run_server(tmp_path_factory.mktemp("backup-server")) as url:
        yield url


def _confirm_with_password(page):
    page.fill("#confirmPassword", ADMIN_PASSWORD)
    page.click("#confirmAcceptBtn")


def _upload_photo(page, name):
    token = page.request.get("/api/auth/csrf").json()["token"]
    response = page.request.post(
        "/api/admin/upload-incoming", multipart={"file": {**photo_file("red"), "name": name}}, headers={"X-CSRF-Token": token},
    )
    assert response.ok, response.text()


def _photo_total(page):
    return page.request.get("/api/admin/incoming").json()["total"]


def _save(page, button, path):
    with page.expect_download() as download:
        page.click(button)
    download.value.save_as(path)
    return path.read_bytes()


def test_backup_downloads_again_then_restores(new_page, tmp_path):
    page = new_page(viewport={"width": 390, "height": 844}, accept_downloads=True)
    log_in(page)
    _upload_photo(page, "before.jpg")
    page.goto("/admin#backup", wait_until="domcontentloaded")
    page.click("#backupCreateBtn")
    _confirm_with_password(page)
    page.wait_for_selector("#backupReady:visible")

    key_file, backup_file = tmp_path / "b.pbkey", tmp_path / "b.pbbak"
    _save(page, "#backupKeyDownloadBtn", key_file)
    first = _save(page, "#backupDownloadBtn", backup_file)
    page.reload(wait_until="domcontentloaded")  # 重新整理後仍可以再下載一次
    assert _save(page, "#backupDownloadBtn", backup_file) == first

    page.click("#backupDeleteBtn")
    page.click("#confirmAcceptBtn")
    page.wait_for_selector("#backupReady", state="hidden")

    _upload_photo(page, "after.jpg")
    assert _photo_total(page) == 2
    page.set_input_files("#restoreFile", backup_file)
    page.set_input_files("#restoreKeyFile", key_file)
    page.click("#restoreUploadBtn")
    page.wait_for_selector("#restoreVerified:visible")
    expect(page.locator("#restoreSpace")).to_contain_text(re.compile(r"需要約 .+目前剩下 "))
    expect(page.locator("#restoreConfirmDeadline")).to_contain_text("前確認還原")

    page.click("#restoreConfirmBtn")
    _confirm_with_password(page)
    page.wait_for_url("**/login**", wait_until="domcontentloaded", timeout=30_000)  # 還原後需要重新登入
    log_in(page)
    assert _photo_total(page) == 1


def _status(**changes):
    now = time.time()
    pending = {
        "id": "x", "filename": "event.pbbak", "state": "verified", "error": None, "deadline": now + 600,
        "info": {"created_at": "2026-12-26T00:00:00Z", "photo_count": 3, "file_count": 5, "total_bytes": 4096,
                 "includes_sensitive": False},
    }
    return {
        "maintenance": False, "pending": pending, "last_result": None, "last_expired": None, "window_seconds": 3600,
        "space": {"required_bytes": 5 * 1024 ** 3, "free_bytes": 1024 ** 3, "problem": "磁碟空間不足"}, **changes,
    }


def test_restore_page_explains_short_space_and_expiry(new_page):
    page = new_page(viewport={"width": 390, "height": 844})
    log_in(page)
    state = _status()
    page.route("**/api/admin/restore/status", lambda route: route.fulfill(json=state))
    page.goto("about:blank")  # 重新載入整頁，不只是換 #
    page.goto("/admin#backup", wait_until="domcontentloaded")
    expect(page.locator("#restoreSpace")).to_contain_text("需要約 5.0 GB，目前剩下 1.0 GB")
    expect(page.locator("#restoreConfirmBtn")).to_be_disabled()

    state.update(pending=None, space=None,
                 last_expired={"filename": "event.pbbak", "at": time.time(), "reason": "confirm"})
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#restoreExpired")).to_contain_text("event.pbbak")
    expect(page.locator("#restoreExpired")).to_contain_text("沒有在")
    expect(page.locator("#restoreUploadBtn")).to_be_visible()
