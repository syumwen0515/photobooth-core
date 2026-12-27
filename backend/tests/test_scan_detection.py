import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from fastapi.staticfiles import StaticFiles
from uvicorn import Config

from app import app_state, auth, config, main, middleware, pickup_codes, rate_limits, route_security, scan_guard


class ScanDetectionTests(unittest.TestCase):
    def setUp(self):
        scan_guard._scan_request_log.clear()
        scan_guard._not_found_log.clear()
        scan_guard._scan_blocked_until.clear()
        self.clock = 1000.0
        self.patches = [
            patch.dict(app_state.runtime_settings._values, {
                "scan_block_threshold": 3,
                "scan_not_found_threshold": 5,
                "scan_detect_window_seconds": 60,
                "scan_block_duration_seconds": 300,
            }),
            patch.object(config, "TRUSTED_PROXY_IPS", set()),
            patch.object(rate_limits, "code_request_log", defaultdict(list)),
            *(patch.object(module, "time", SimpleNamespace(monotonic=lambda: self.clock, time=time.time))
              for module in (middleware, pickup_codes, rate_limits)),
        ]
        for item in self.patches:
            item.start()
        self.client = TestClient(main.app)

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        scan_guard._scan_request_log.clear()
        scan_guard._not_found_log.clear()
        scan_guard._scan_blocked_until.clear()

    def test_favicon_request_returns_no_content_without_scan_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(config, "FAVICON_FILE", Path(directory) / "missing.ico"), \
                 patch.object(scan_guard, "record_scan_probe", wraps=scan_guard.record_scan_probe) as record:
                response = self.client.get("/favicon.ico")

        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.content, b"")
        record.assert_not_called()

    def test_sensitive_paths_normalize_and_keep_normal_requests_working(self):
        with patch.object(scan_guard, "record_scan_probe", wraps=scan_guard.record_scan_probe) as record:
            for path in ("/.ENV", "/%2F.GiT//config"):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertIn("Content-Security-Policy", response.headers)
                self.assertEqual(self.client.get("/").status_code, 200)
            self.assertEqual([call.args[1] for call in record.call_args_list], ["/.env", "/.git/config"])

        with self.assertLogs("app", level="WARNING") as logs:
            response = self.client.get("/.env.production")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["retry-after"], "300")
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("testclient", logs.output[0])
        self.assertIn("/.env.production", logs.output[0])
        self.assertIn("Content-Security-Policy", response.headers)
        self.assertEqual(self.client.get("/").status_code, 429)
        self.assertEqual(self.client.get("/debug").status_code, 429)
        self.assertEqual(self.client.get("/static/incoming/example.jpg").status_code, 429)

        self.clock += 300
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/debug").status_code, 404)

    def test_unmatched_404s_count_but_matched_routes_do_not(self):
        for _ in range(4):
            self.assertEqual(self.client.get("/api/photo/NOTACODE").status_code, 404)
            self.assertEqual(self.client.get("/.well-known/acme-challenge/missing").status_code, 404)
            self.assertEqual(self.client.get("/static/bg/missing.jpg").status_code, 404)
        self.assertEqual(scan_guard._scan_request_log, {})
        self.assertEqual(scan_guard._not_found_log, {})
        for number in range(4):
            self.assertEqual(self.client.get(f"/nonexistent-{number}").status_code, 404)
        self.assertEqual(self.client.get("/nonexistent-last").status_code, 429)

    def test_mistyped_urls_and_attack_paths_are_counted_separately(self):
        for number in range(4):
            self.assertEqual(self.client.get(f"/typo-{number}").status_code, 404)
        self.assertEqual(self.client.get("/.env").status_code, 404)
        self.assertEqual(self.client.get("/.git/config").status_code, 404)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/wp-login.php").status_code, 429)

    def test_files_browsers_ask_for_on_their_own_never_count(self):
        with patch.object(config, "FAVICON_FILE", Path("/nonexistent/favicon.ico")):
            for _ in range(3):
                for path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png",
                             "/apple-touch-icon-120x120.png", "/apple-touch-icon-120x120-precomposed.png"):
                    self.assertEqual(self.client.get(path).status_code, 204, path)
                for path in ("/favicon.png", "/site.webmanifest", "/browserconfig.xml", "/sitemap.xml"):
                    self.assertEqual(self.client.get(path).status_code, 404, path)
        self.assertEqual(scan_guard._not_found_log, {})
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_signed_in_admin_is_not_blocked_by_others_on_the_same_wifi(self):
        for _ in range(3):
            self.client.get("/.env")
        self.assertEqual(self.client.get("/login").status_code, 429)
        token = auth.create_session("staff")
        self.addCleanup(auth.destroy_session, token)
        admin = TestClient(main.app, cookies={config.SESSION_COOKIE_NAME: token})
        self.addCleanup(admin.close)
        self.assertEqual(admin.get("/admin").status_code, 200)
        self.assertEqual(admin.get("/.env").status_code, 404)
        scan_guard._scan_blocked_until.clear()
        for number in range(20):
            admin.get(f"/typo-{number}")
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_blocked_page_is_a_web_page_with_the_remaining_time(self):
        for _ in range(3):
            self.client.get("/.env")
        self.clock += 100
        page = self.client.get("/", headers={"Accept": "text/html,*/*"})
        self.assertEqual(page.status_code, 429)
        self.assertIn("text/html", page.headers["content-type"])
        self.assertIn('data-seconds="200"', page.text)
        self.assertNotIn("__CSP_NONCE__", page.text)
        self.assertEqual(page.headers["cache-control"], "no-store")
        api = self.client.get("/api/gallery")
        self.assertEqual(api.headers["content-type"], "application/json")
        self.assertEqual(api.headers["x-limit-reason"], "blocked")

    def test_existing_routes_and_static_protection_are_unchanged(self):
        self.assertEqual(self.client.get("/debug").status_code, 404)
        for path in ("/", "/app", "/login", "/api/gallery"):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        response = self.client.get("/static/incoming/example.jpg")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(len(scan_guard._scan_request_log["testclient"]), 1)

    def test_low_frequency_and_cleanup_preserve_active_blocks(self):
        self.assertEqual(self.client.get("/.git/config").status_code, 404)
        self.clock += 61
        self.assertEqual(self.client.get("/.git/config").status_code, 404)
        self.assertEqual(len(scan_guard._scan_request_log["testclient"]), 1)
        scan_guard._scan_request_log["orphan"] = [self.clock - 60]
        scan_guard._scan_blocked_until["expired"] = self.clock
        scan_guard._scan_blocked_until["active"] = self.clock + 1
        scan_guard.cleanup_scan_records(self.clock)
        self.assertNotIn("orphan", scan_guard._scan_request_log)
        self.assertNotIn("expired", scan_guard._scan_blocked_until)
        self.assertIn("active", scan_guard._scan_blocked_until)
        self.clock += 61
        scan_guard.cleanup_scan_records(self.clock)
        self.assertEqual(scan_guard._scan_request_log, {})
        self.assertEqual(scan_guard._scan_blocked_until, {})

    def test_forwarded_for_only_used_for_trusted_proxy(self):
        for ip in ("192.0.2.1", "192.0.2.2", "192.0.2.3"):
            response = self.client.get("/debug", headers={"X-Forwarded-For": ip})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(set(scan_guard._scan_blocked_until), {"testclient"})
        scan_guard._scan_request_log.clear()
        scan_guard._scan_blocked_until.clear()

        with patch.object(config, "TRUSTED_PROXY_IPS", {"testclient"}):
            for _ in range(3):
                response = self.client.get("/debug", headers={"X-Forwarded-For": "192.0.2.1"})
            self.assertEqual(response.status_code, 429)
            self.assertEqual(self.client.get("/", headers={"X-Forwarded-For": "192.0.2.2"}).status_code, 200)
            self.assertEqual(set(scan_guard._scan_blocked_until), {"192.0.2.1"})

    def test_sensitive_prefix_requires_path_boundary(self):
        self.assertTrue(scan_guard.is_sensitive_scan_path(scan_guard.normalize_scan_path("/ACTUATOR//health")))
        self.assertFalse(scan_guard.is_sensitive_scan_path(scan_guard.normalize_scan_path("/debugger")))
        self.assertFalse(scan_guard.is_sensitive_scan_path(scan_guard.normalize_scan_path("/.well-known/security.txt")))

    def test_nested_sensitive_paths_are_blocked_before_routing(self):
        paths = ("/backend///%2eenv", "/backend/.GiT/config", "/backend/.git/HEAD")
        nested_results = []
        original_check = scan_guard.is_nested_sensitive_scan_path

        def capture(path, request):
            result = original_check(path, request)
            nested_results.append(result)
            return result

        with patch.object(scan_guard, "record_scan_probe", wraps=scan_guard.record_scan_probe) as record, \
             patch.object(scan_guard, "is_nested_sensitive_scan_path", side_effect=capture):
            for index, path in enumerate(paths):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 429 if index == len(paths) - 1 else 404)
                self.assertIn("Content-Security-Policy", response.headers)
            self.assertEqual([call.args[1] for call in record.call_args_list],
                             ["/backend/.env", "/backend/.git/config", "/backend/.git/head"])
        self.assertEqual(nested_results, [True, True, True])
        self.assertEqual(response.status_code, 429)

    def test_nested_exceptions_and_near_matches(self):
        for path in ("/.well-known/acme/.env", "/static/bg/.env",
                     "/static/fonts/.git/config", "/download/.env",
                     "/api/photo/.env", "/static/incoming/.git/head"):
            with patch.object(scan_guard, "record_scan_probe", wraps=scan_guard.record_scan_probe) as record:
                response = self.client.get(path)
                self.assertIn(response.status_code, (401, 404), path)
                record.assert_not_called()
        self.assertEqual(scan_guard._scan_request_log, {})
        for path in ("/backend/.env.local", "/backend/.git/config.bak"):
            results = []
            original_check = scan_guard.is_nested_sensitive_scan_path

            def capture(normalized_path, request):
                result = original_check(normalized_path, request)
                results.append(result)
                return result

            with patch.object(scan_guard, "is_nested_sensitive_scan_path", side_effect=capture):
                self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(results, [False])

    def test_existing_file_in_new_static_mount_is_not_intercepted(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".env").write_text("static content", encoding="utf-8")
            main.app.mount("/test-static", StaticFiles(directory=directory), name="test-static")
            mount = main.app.router.routes[-1]
            rule = route_security.Rule(route_security.PUBLIC, "test-static", "測試")
            try:
                self.assertEqual(self.client.get("/test-static/.env").status_code, 403)  # 還沒登記分類
                self.enterContext(patch.dict(route_security.ROUTES, {(route_security.MOUNT, "/test-static"): rule}))
                response = self.client.get("/test-static/.env")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, "static content")
                self.assertEqual(scan_guard._scan_request_log, {})
            finally:
                main.app.router.routes.remove(mount)

    def test_uvicorn_proxy_headers_are_disabled(self):
        server = Config(main.app, proxy_headers=False, forwarded_allow_ips="testclient")
        server.load()
        client = TestClient(server.loaded_app)
        try:
            for ip in ("192.0.2.1", "192.0.2.2", "192.0.2.3"):
                response = client.get("/debug", headers={"X-Forwarded-For": ip})
            self.assertEqual(response.status_code, 429)
            self.assertEqual(set(scan_guard._scan_blocked_until), {"testclient"})
            scan_guard._scan_blocked_until.clear()
            with patch.object(config, "TRUSTED_PROXY_IPS", {"testclient"}):
                for _ in range(3):
                    response = client.get("/debug", headers={"X-Forwarded-For": "192.0.2.1"})
                self.assertEqual(response.status_code, 429)
                self.assertEqual(set(scan_guard._scan_blocked_until), {"192.0.2.1"})
        finally:
            client.close()

    def test_start_scripts_disable_uvicorn_proxy_headers(self):
        root = Path(__file__).resolve().parents[2]
        for filename in ("start.sh", "start.bat"):
            self.assertIn("--no-proxy-headers", (root / filename).read_text(encoding="utf-8"))

    def test_environment_configuration_and_invalid_threshold(self):
        env = os.environ.copy()
        env.update({
            "SCAN_DETECT_WINDOW_SECONDS": "15",
            "SCAN_BLOCK_THRESHOLD": "2",
            "SCAN_BLOCK_DURATION_SECONDS": "45",
            "SCAN_SENSITIVE_PATHS": "/private,/secret*",
            "SCAN_NESTED_SENSITIVE_SUFFIXES": "/private/.env",
        })
        result = subprocess.run(
            [sys.executable, "-c",
             "from app.config import SCAN_DETECT_WINDOW_SECONDS, SCAN_BLOCK_THRESHOLD, "
             "SCAN_BLOCK_DURATION_SECONDS, SCAN_SENSITIVE_PATHS, SCAN_NESTED_SENSITIVE_SUFFIXES; "
             "print(SCAN_DETECT_WINDOW_SECONDS, SCAN_BLOCK_THRESHOLD, "
             "SCAN_BLOCK_DURATION_SECONDS, *SCAN_SENSITIVE_PATHS, *SCAN_NESTED_SENSITIVE_SUFFIXES)"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(result.stdout.strip(), "15 2 45 /private /secret* /private/.env")
        env["SCAN_BLOCK_THRESHOLD"] = "0"
        invalid = subprocess.run(
            [sys.executable, "-c", "import app.config"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("SCAN_BLOCK_THRESHOLD", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
