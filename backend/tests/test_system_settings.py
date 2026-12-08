import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, main
from app.config import SYSTEM_SETTING_SPECS
from app.runtime_settings import RuntimeSettings, SettingsValidationError


class RuntimeSettingsUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "system_settings.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    def make(self, environ=None):
        return RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ=environ or {})

    def test_defaults_without_file(self):
        settings = self.make()
        for spec in SYSTEM_SETTING_SPECS:
            self.assertEqual(settings.get(spec["key"]), spec["default"])
        self.assertFalse(self.path.exists())

    def test_update_validates_bounds_and_types_atomically(self):
        settings = self.make()
        with self.assertRaises(SettingsValidationError):
            settings.update({"login_rate_limit": 4})  # 低於下限 5，避免把自己鎖在外面
        with self.assertRaises(SettingsValidationError):
            settings.update({"login_rate_limit": "10"})
        with self.assertRaises(SettingsValidationError):
            settings.update({"login_rate_limit": True})
        with self.assertRaises(SettingsValidationError):
            settings.update({"unknown": 1})
        with self.assertRaises(SettingsValidationError):
            # 一項無效則全部不寫入
            settings.update({"selfie_rate_limit": 3, "log_level": "TRACE"})
        self.assertFalse(self.path.exists())
        self.assertEqual(settings.get("selfie_rate_limit"), dict(
            (s["key"], s["default"]) for s in SYSTEM_SETTING_SPECS)["selfie_rate_limit"])

        changed = settings.update({"login_rate_limit": 20, "log_level": "debug"})
        self.assertEqual(set(changed), {"login_rate_limit", "log_level"})
        self.assertEqual(settings.get("log_level"), "DEBUG")
        self.assertEqual(json.loads(self.path.read_text()), {"login_rate_limit": 20, "log_level": "DEBUG"})

        # None 恢復預設並從檔案移除
        settings.update({"login_rate_limit": None})
        self.assertNotIn("login_rate_limit", json.loads(self.path.read_text()))

    def test_environment_variable_wins_and_is_read_only(self):
        self.path.write_text(json.dumps({"login_rate_limit": 50}))
        settings = self.make({"LOGIN_RATE_LIMIT": "10"})
        default = next(s["default"] for s in SYSTEM_SETTING_SPECS if s["key"] == "login_rate_limit")
        self.assertEqual(settings.get("login_rate_limit"), default)
        item = next(i for i in settings.describe() if i["key"] == "login_rate_limit")
        self.assertTrue(item["env_locked"])
        self.assertFalse(item["customized"])
        with self.assertRaises(SettingsValidationError):
            settings.update({"login_rate_limit": 30})

    def test_invalid_file_values_are_ignored(self):
        self.path.write_text(json.dumps({"login_rate_limit": 1, "selfie_rate_limit": 9, "x": 3}))
        settings = self.make()
        self.assertEqual(settings.get("selfie_rate_limit"), 9)
        self.assertNotEqual(settings.get("login_rate_limit"), 1)
        self.path.write_text("not json")
        settings.load()
        self.assertNotEqual(settings.get("selfie_rate_limit"), 9)

    def test_reset_removes_file(self):
        settings = self.make()
        settings.update({"scan_block_threshold": 9})
        settings.reset()
        self.assertFalse(self.path.exists())
        self.assertNotEqual(settings.get("scan_block_threshold"), 9)


class SystemSettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "system_settings.json"
        self.settings = RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={})
        self.patch = patch.object(main, "_runtime_settings", self.settings)
        self.patch.start()
        self.original_window = main._restore_jobs.window_seconds
        self.original_level = logging.getLogger().level
        self.client = TestClient(main.app)
        self.tokens = []

    def tearDown(self):
        for token in self.tokens:
            auth.destroy_session(token)
        main._restore_jobs.window_seconds = self.original_window
        logging.getLogger().setLevel(self.original_level)
        main._login_request_log.clear()
        self.patch.stop()
        self.temp_dir.cleanup()

    def login(self, username="admin"):
        token = auth.create_session(username)
        self.tokens.append(token)
        self.client.cookies.set(main.SESSION_COOKIE_NAME, token)
        return self.client.get("/api/auth/csrf").json()["token"]

    def put(self, csrf, values):
        return self.client.put(
            main.API_ADMIN_SYSTEM_SETTINGS_ROUTE, headers={"X-CSRF-Token": csrf}, json={"values": values},
        )

    def test_requires_super_admin(self):
        self.assertEqual(self.client.get(main.API_ADMIN_SYSTEM_SETTINGS_ROUTE).status_code, 401)
        csrf = self.login("staff")
        self.assertEqual(self.client.get(main.API_ADMIN_SYSTEM_SETTINGS_ROUTE).status_code, 403)
        self.assertEqual(self.put(csrf, {"login_rate_limit": 20}).status_code, 403)
        self.assertFalse(self.path.exists())

    def test_requires_csrf(self):
        self.login()
        response = self.client.put(main.API_ADMIN_SYSTEM_SETTINGS_ROUTE, json={"values": {"login_rate_limit": 20}})
        self.assertEqual(response.status_code, 403)

    def test_update_takes_effect_immediately(self):
        csrf = self.login()
        listing = self.client.get(main.API_ADMIN_SYSTEM_SETTINGS_ROUTE).json()["settings"]
        self.assertEqual({item["key"] for item in listing}, {s["key"] for s in SYSTEM_SETTING_SPECS})

        self.assertEqual(self.put(csrf, {"login_rate_limit": 2}).status_code, 400)
        response = self.put(csrf, {
            "login_rate_limit": 5,
            "backup_restore_window_seconds": 600,
            "log_level": "WARNING",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["changed"], ["backup_restore_window_seconds", "log_level", "login_rate_limit"])
        self.assertEqual(main._restore_jobs.window_seconds, 600)
        self.assertEqual(logging.getLogger().level, logging.WARNING)

        main._login_request_log.clear()
        for _ in range(5):
            self.assertTrue(main._check_login_rate_limit("198.51.100.7"))
        self.assertFalse(main._check_login_rate_limit("198.51.100.7"))

    def test_reload_after_restore_and_reset(self):
        csrf = self.login()
        self.put(csrf, {"selfie_rate_limit": 12})
        self.path.write_text(json.dumps({"selfie_rate_limit": 30}))
        with patch.object(main.auth, "init"), patch.object(main, "_load_line_config", return_value=None):
            main._reload_state_after_restore()
        self.assertEqual(main._setting("selfie_rate_limit"), 30)
        self.settings.reset()
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
