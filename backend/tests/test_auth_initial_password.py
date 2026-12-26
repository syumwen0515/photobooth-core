import io
import json
import logging
import os
import secrets
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import auth
from app.config import LOG_FORMAT
from app.log_store import LogStore, Redactor


class InitialAdminPasswordTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.accounts_file = Path(self.temp_dir.name) / "accounts.json"
        self.password_file = Path(self.temp_dir.name) / "initial-admin-password.txt"
        auth._sessions.clear()
        auth._failed_logins.clear()

    def tearDown(self):
        auth._sessions.clear()
        auth._failed_logins.clear()
        self.temp_dir.cleanup()

    def test_new_install_does_not_use_predictable_password(self):
        with patch.object(auth, "INITIAL_ADMIN_PASSWORD_FILE", self.password_file):
            with self.assertLogs("app.auth", level="WARNING") as captured:
                auth.init(self.accounts_file)

        self.assertFalse(auth.verify_credentials("admin", "admin"))
        generated_password = self.password_file.read_text(encoding="utf-8").strip()
        self.assertGreaterEqual(len(generated_password), 20)
        self.assertTrue(auth.verify_credentials("admin", generated_password))
        # 密碼只在 0600 檔案中，日誌只提到檔案位置
        self.assertTrue(all(generated_password not in line for line in captured.output))
        self.assertIn(str(self.password_file), "\n".join(captured.output))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.password_file.stat().st_mode), 0o600)

    def test_generated_password_never_reaches_log_file(self):
        root = logging.getLogger()
        store = LogStore(Path(self.temp_dir.name) / "logs", "test.log", 64 * 1024, 1, LOG_FORMAT, Redactor())
        self.assertTrue(store.install([root]))
        try:
            with patch.object(auth, "INITIAL_ADMIN_PASSWORD_FILE", self.password_file):
                auth.init(self.accounts_file)
        finally:
            store.uninstall()
        generated_password = self.password_file.read_text(encoding="utf-8").strip()
        content = store.path.read_text(encoding="utf-8")
        self.assertIn("初次啟動管理員密碼", content)
        self.assertNotIn(generated_password, content)

    def test_unwritable_password_file_falls_back_to_stderr_only(self):
        blocker = Path(self.temp_dir.name) / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        stderr = io.StringIO()
        with patch.object(auth, "INITIAL_ADMIN_PASSWORD_FILE", blocker / "pw.txt"), \
                patch("sys.stderr", stderr), \
                self.assertLogs("app.auth", level="WARNING") as captured:
            auth.init(self.accounts_file)
        generated_password = stderr.getvalue().strip().rsplit("：", 1)[-1]
        self.assertTrue(auth.verify_credentials("admin", generated_password))
        self.assertTrue(all(generated_password not in line for line in captured.output))

    def test_password_file_removed_after_admin_changes_password(self):
        with patch.object(auth, "INITIAL_ADMIN_PASSWORD_FILE", self.password_file):
            auth.init(self.accounts_file)
            self.assertTrue(self.password_file.exists())
            auth.add_account("staff", "staff-password-123")
            auth.change_password("staff", "staff-password-456")
            self.assertTrue(self.password_file.exists())

            ok, _ = auth.change_password("admin", "changed-admin-password")
            self.assertTrue(ok)
            self.assertFalse(self.password_file.exists())

    def test_stale_password_file_removed_on_startup(self):
        with patch.object(auth, "INITIAL_ADMIN_PASSWORD_FILE", self.password_file):
            auth.init(self.accounts_file)
            auth.init(self.accounts_file)  # 還沒改密碼：檔案保留
            self.assertTrue(self.password_file.exists())

            password = self.password_file.read_text(encoding="utf-8")
            accounts = json.loads(self.accounts_file.read_text(encoding="utf-8"))
            accounts[0]["salt"] = secrets.token_hex(16)
            accounts[0]["password_hash"] = auth._hash_password_pbkdf2("changed-elsewhere-123", accounts[0]["salt"])
            self.accounts_file.write_text(json.dumps(accounts), encoding="utf-8")
            self.password_file.write_text(password, encoding="utf-8")

            auth.init(self.accounts_file)
            self.assertFalse(self.password_file.exists())

    def test_legacy_log_line_is_redacted(self):
        line = "[2026-12-01 10:00:00,000] WARNING: 初次啟動管理員密碼（請立即保存）：Abc-123_xyzLegacyPw"
        self.assertNotIn("Abc-123_xyzLegacyPw", Redactor().redact(line))

    def test_existing_admin_admin_account_is_rotated(self):
        salt = secrets.token_hex(16)
        self.accounts_file.write_text(
            json.dumps([{
                "username": "admin",
                "password_hash": auth._hash_password_pbkdf2("admin", salt),
                "salt": salt,
                "algo": "pbkdf2",
            }]),
            encoding="utf-8",
        )

        replacement = "replacement-password-2026"
        with patch.object(auth, "INITIAL_ADMIN_PASSWORD", replacement):
            auth.init(self.accounts_file)

        self.assertFalse(auth.verify_credentials("admin", "admin"))
        self.assertTrue(auth.verify_credentials("admin", replacement))

    def test_corrupt_account_file_fails_closed(self):
        self.accounts_file.write_text("{invalid", encoding="utf-8")

        with self.assertRaisesRegex(RuntimeError, "帳號資料無法讀取"):
            auth.init(self.accounts_file)

        self.assertEqual(self.accounts_file.read_text(encoding="utf-8"), "{invalid")

    def test_password_change_revokes_all_user_sessions(self):
        with patch.object(auth, "INITIAL_ADMIN_PASSWORD", "test-initial-admin-password"):
            auth.init(self.accounts_file)
        auth.add_account("staff", "old-password-123")
        sessions = [auth.create_session("staff") for _ in range(2)]

        ok, _ = auth.change_password("staff", "new-password-123")

        self.assertTrue(ok)
        self.assertTrue(all(auth.validate_session(token) is None for token in sessions))

    def test_account_deletion_revokes_all_user_sessions(self):
        with patch.object(auth, "INITIAL_ADMIN_PASSWORD", "test-initial-admin-password"):
            auth.init(self.accounts_file)
        auth.add_account("staff", "old-password-123")
        sessions = [auth.create_session("staff") for _ in range(2)]

        ok, _ = auth.delete_account("staff")

        self.assertTrue(ok)
        self.assertTrue(all(auth.validate_session(token) is None for token in sessions))


if __name__ == "__main__":
    unittest.main()