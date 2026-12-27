import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import app_state, auth, config, connection_settings, main, rate_limits, restore_flow, scan_guard
from app.config import SYSTEM_SETTING_SPECS
from app.runtime_settings import RuntimeSettings, SettingsValidationError
from mfa_helpers import operator_session, send_codes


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
            expected = list(spec["default"]) if spec["kind"] == "list" else spec["default"]
            self.assertEqual(settings.get(spec["key"]), expected)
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
        self.patch = patch.object(app_state, "runtime_settings", self.settings)
        self.patch.start()
        self.original_window = app_state.restore_jobs.window_seconds
        self.original_level = logging.getLogger().level
        self.client = TestClient(main.app)
        self.tokens = []

    def tearDown(self):
        for token in self.tokens:
            auth.destroy_session(token)
        app_state.restore_jobs.window_seconds = self.original_window
        logging.getLogger().setLevel(self.original_level)
        rate_limits.login_request_log.clear()
        self.patch.stop()
        self.temp_dir.cleanup()

    def login(self, username="admin"):
        token = operator_session(username)
        self.tokens.append(token)
        self.client.cookies.set(config.SESSION_COOKIE_NAME, token)
        return self.client.get("/api/auth/csrf").json()["token"]

    def put(self, csrf, values):
        return self.client.put(
            config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, headers={"X-CSRF-Token": csrf}, json={"values": values},
        )

    def test_requires_super_admin(self):
        self.assertEqual(self.client.get(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE).status_code, 401)
        csrf = self.login("staff")
        self.assertEqual(self.client.get(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE).status_code, 403)
        self.assertEqual(self.put(csrf, {"login_rate_limit": 20}).status_code, 403)
        self.assertFalse(self.path.exists())

    def test_requires_csrf(self):
        self.login()
        response = self.client.put(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, json={"values": {"login_rate_limit": 20}})
        self.assertEqual(response.status_code, 403)

    def test_update_takes_effect_immediately(self):
        csrf = self.login()
        listing = self.client.get(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE).json()["settings"]
        self.assertEqual({item["key"] for item in listing}, {s["key"] for s in SYSTEM_SETTING_SPECS})

        self.assertEqual(self.put(csrf, {"login_rate_limit": 2}).status_code, 400)
        response = self.put(csrf, {
            "login_rate_limit": 5,
            "backup_restore_window_seconds": 600,
            "log_level": "WARNING",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["changed"], ["backup_restore_window_seconds", "log_level", "login_rate_limit"])
        self.assertEqual(app_state.restore_jobs.window_seconds, 600)
        self.assertEqual(logging.getLogger().level, logging.WARNING)

        rate_limits.login_request_log.clear()
        for _ in range(5):
            self.assertTrue(rate_limits.check_login_rate_limit("198.51.100.7"))
        self.assertFalse(rate_limits.check_login_rate_limit("198.51.100.7"))

    def test_reload_after_restore_and_reset(self):
        csrf = self.login()
        self.put(csrf, {"selfie_rate_limit": 12})
        self.path.write_text(json.dumps({"selfie_rate_limit": 30}))
        with patch.object(auth, "init"), patch.object(connection_settings, "load_line_config", return_value=None):
            restore_flow._reload_state_after_restore()
        self.assertEqual(app_state.setting("selfie_rate_limit"), 30)
        self.settings.reset()
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()


class ListSettingsUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "system_settings.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_list_items_are_normalized_and_validated(self):
        settings = RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={})
        settings.update({
            "admin_allowed_networks": ["192.168.1.7/24", " 10.0.0.1 ", "", "192.168.1.0/24"],
            "csrf_trusted_origins": ["HTTPS://Photo.Example.com/"],
            "scan_sensitive_paths": ["/Secret/", "/private*"],
        })
        self.assertEqual(settings.get("admin_allowed_networks"), ["192.168.1.0/24", "10.0.0.1/32"])
        self.assertEqual(settings.get("csrf_trusted_origins"), ["https://photo.example.com"])
        self.assertEqual(settings.get("scan_sensitive_paths"), ["/secret", "/private*"])
        for key, value in (
            ("admin_allowed_networks", ["not-an-ip"]),
            ("csrf_trusted_origins", ["https://example.com/path"]),
            ("cors_origins", ["*"]),
            ("cors_origins", "https://example.com"),
            ("scan_sensitive_paths", ["/a*b"]),
            ("scan_nested_sensitive_suffixes", ["/../x"]),
            ("admin_allowed_networks", [f"10.0.{i // 256}.{i % 256}" for i in range(65)]),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(SettingsValidationError):
                settings.update({key: value})

    def test_empty_list_environment_variable_still_locks(self):
        settings = RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={"SCAN_SENSITIVE_PATHS": ""})
        item = next(i for i in settings.describe() if i["key"] == "scan_sensitive_paths")
        self.assertTrue(item["env_locked"])
        with self.assertRaises(SettingsValidationError):
            settings.update({"scan_sensitive_paths": ["/x"]})


class AccessSettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "system_settings.json"
        self.settings = RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={})
        self.patches = [
            patch.object(app_state, "runtime_settings", self.settings),
            patch.object(config, "TRUSTED_PROXY_IPS", set()),
            patch.object(auth, "verify_credentials", side_effect=lambda user, pw, scope="": pw == "right"),
        ]
        for item in self.patches:
            item.start()
        self.tokens = []

    def tearDown(self):
        for token in self.tokens:
            auth.destroy_session(token)
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    def client(self, ip):
        client = send_codes(TestClient(main.app, client=(ip, 1234)))
        token = operator_session()
        self.tokens.append(token)
        client.cookies.set(config.SESSION_COOKIE_NAME, token)
        return client, client.get("/api/auth/csrf").json()["token"]

    def put(self, client, csrf, values, password="right", headers=None):
        body = {"values": values}
        if password is not None:
            body["password"] = password
        return client.put(
            config.API_ADMIN_SYSTEM_SETTINGS_ROUTE,
            headers={"X-CSRF-Token": csrf, **(headers or {})}, json=body,
        )

    def test_allowlist_requires_password_and_cannot_lock_out_current_ip(self):
        client, csrf = self.client("198.51.100.9")
        self.assertEqual(self.put(client, csrf, {"admin_allowed_networks": ["198.51.100.0/24"]}, password=None).status_code, 400)
        self.assertEqual(self.put(client, csrf, {"admin_allowed_networks": ["198.51.100.0/24"]}, password="wrong").status_code, 403)
        blocked = self.put(client, csrf, {"admin_allowed_networks": ["203.0.113.0/24"]})
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("198.51.100.9", blocked.json()["detail"])
        self.assertFalse(self.path.exists())

        ok = self.put(client, csrf, {"admin_allowed_networks": ["198.51.100.0/24"]})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(client.get("/login").status_code, 200)
        other = TestClient(main.app, client=("203.0.113.5", 1234))
        self.assertEqual(other.get("/login").status_code, 403)
        self.assertEqual(other.get("/api/auth/csrf").status_code, 403)
        # 不需要每次輸入密碼的設定照常儲存
        self.assertEqual(self.put(client, csrf, {"login_rate_limit": 20}, password=None).status_code, 200)

    def test_direct_local_access_is_rescue_but_proxied_loopback_is_not(self):
        self.settings.update({"admin_allowed_networks": ["203.0.113.0/24"]})
        local = TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 1234))
        self.assertEqual(local.get("/login").status_code, 200)
        # ngrok／反向代理從本機轉送進來，但會帶轉送標頭
        self.assertEqual(local.get("/login", headers={"X-Forwarded-For": "198.51.100.9"}).status_code, 403)
        # 代理漏加轉送標頭時，網址主機仍是對外網域，不能因此繞過白名單
        self.assertEqual(local.get("/login", headers={"Host": "photo.example.com"}).status_code, 403)
        ipv6_local = TestClient(main.app, base_url="http://[::1]:8000", client=("::1", 1234))
        self.assertEqual(ipv6_local.get("/login").status_code, 200)

    def test_ssh_tunnel_localhost_origin_works_in_production(self):
        """ssh -L 8000:127.0.0.1:8000 後以 http://localhost:8000 開後台：正式模式也要能登入操作。"""
        with patch.object(config, "PRODUCTION_MODE", True), patch.object(config, "PUBLIC_BASE_URL", "https://photo.example.com"):
            local = TestClient(main.app, base_url="http://localhost:8000", client=("127.0.0.1", 1234))
            csrf = local.get("/api/auth/csrf").json()["token"]
            login = local.post(
                "/api/auth/login",
                headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:8000"},
                json={"username": "admin", "password": "wrong"},
            )
            self.assertNotEqual(login.status_code, 403, login.text)
            # 經代理／ngrok 轉送（帶轉送標頭）的 localhost 來源不適用
            proxied = local.post(
                "/api/auth/login",
                headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:8000", "X-Forwarded-For": "198.51.100.9"},
                json={"username": "admin", "password": "wrong"},
            )
            self.assertEqual(proxied.status_code, 403)
            # 本機連線但 Host 不是 loopback 名稱（DNS rebinding）也不適用
            rebinding = TestClient(main.app, base_url="http://evil.example:8000", client=("127.0.0.1", 1234))
            csrf = rebinding.get("/api/auth/csrf").json()["token"]
            blocked = rebinding.post(
                "/api/auth/login",
                headers={"X-CSRF-Token": csrf, "Origin": "http://evil.example:8000"},
                json={"username": "admin", "password": "wrong"},
            )
            self.assertEqual(blocked.status_code, 403)

    def test_trusted_origins_cannot_drop_current_origin(self):
        with patch.object(config, "PRODUCTION_MODE", True), patch.object(config, "PUBLIC_BASE_URL", ""):
            self.settings.update({"csrf_trusted_origins": ["https://admin.example.com"]})
            client, csrf = self.client("198.51.100.9")
            origin = {"Origin": "https://admin.example.com"}
            blocked = self.put(client, csrf, {"csrf_trusted_origins": ["https://other.example.com"]}, headers=origin)
            self.assertEqual(blocked.status_code, 400)
            ok = self.put(client, csrf, {"csrf_trusted_origins": ["https://admin.example.com", "https://other.example.com"]}, headers=origin)
            self.assertEqual(ok.status_code, 200, ok.text)

    def test_cors_origins_apply_immediately(self):
        client, csrf = self.client("198.51.100.9")
        probe = {"Origin": "https://kiosk.example.com"}
        self.assertNotIn("access-control-allow-origin", client.get("/api/gallery", headers=probe).headers)
        self.assertEqual(self.put(client, csrf, {"cors_origins": ["https://kiosk.example.com"]}).status_code, 200)
        self.assertEqual(
            client.get("/api/gallery", headers=probe).headers.get("access-control-allow-origin"),
            "https://kiosk.example.com",
        )

    def test_scan_lists_cannot_block_existing_routes(self):
        client, csrf = self.client("198.51.100.9")
        for values in (
            {"scan_sensitive_paths": ["/api*"]},
            {"scan_sensitive_paths": ["/download"]},
            {"scan_nested_sensitive_suffixes": ["/login"]},
        ):
            with self.subTest(values=values):
                self.assertEqual(self.put(client, csrf, values).status_code, 400)
        ok = self.put(client, csrf, {"scan_sensitive_paths": ["/.env", "/wp-admin*"]})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertTrue(scan_guard.is_sensitive_scan_path("/wp-admin/setup.php"))
        self.assertFalse(scan_guard.is_sensitive_scan_path("/phpinfo.php"))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "system_settings.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_running_server_picks_up_external_file_changes(self):
        server = RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={})
        server.update({"admin_allowed_networks": ["203.0.113.0/24"], "login_rate_limit": 20})
        self.assertFalse(server.reload_if_changed())
        # 另一個程序（settings_cli）修改設定檔
        other = RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={})
        other.update({"admin_allowed_networks": None})
        self.assertTrue(server.reload_if_changed())
        self.assertEqual(server.get("admin_allowed_networks"), [])
        self.assertEqual(server.get("login_rate_limit"), 20)

    def test_cli_reset_access_clears_only_access_settings(self):
        from app import settings_cli

        RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={}).update({
            "admin_allowed_networks": ["203.0.113.0/24"],
            "csrf_trusted_origins": ["https://admin.example.com"],
            "login_rate_limit": 20,
        })
        factory = lambda: RuntimeSettings(SYSTEM_SETTING_SPECS, self.path, environ={})  # noqa: E731
        with patch.object(settings_cli, "_settings", factory):
            self.assertEqual(settings_cli.main(["reset-access"]), 0)
            self.assertEqual(settings_cli.main(["reset", "nope"]), 2)
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored, {"login_rate_limit": 20})

    def test_cli_reports_env_locked_settings(self):
        from app import settings_cli

        factory = lambda: RuntimeSettings(  # noqa: E731
            SYSTEM_SETTING_SPECS, self.path, environ={"ADMIN_ALLOWED_NETWORKS": "10.0.0.0/8"})
        with patch.object(settings_cli, "_settings", factory):
            self.assertEqual(settings_cli.main(["reset", "admin_allowed_networks"]), 1)
