"""經 ngrok 轉送時的客人 IP。

ngrok 從本機 loopback 連進服務，並在 X-Forwarded-For 最後「附加」客人真實 IP，
保留客人自己送的值（https://ngrok.com/docs/universal-gateway/http）。這裡模擬 ngrok 送到服務的請求。
"""
import unittest
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import patch
import time

from fastapi.testclient import TestClient

from app import (
    app_state, auth, config, main, middleware, ngrok_manager, pickup_codes, rate_limits, request_security, scan_guard,
)

VISITOR = "198.51.100.4"
OTHER_VISITOR = "198.51.100.5"


def ngrok_headers(visitor, spoofed=None):
    """ngrok 實際送到上游的轉送標頭：客人自己填的值在前，ngrok 附加的真實 IP 在最後。"""
    forwarded_for = f"{spoofed}, {visitor}" if spoofed else visitor
    return {
        "X-Forwarded-For": forwarded_for,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "photo.example.ngrok.app",
    }


class NgrokClientIpTests(unittest.TestCase):
    def setUp(self):
        scan_guard._scan_request_log.clear()
        scan_guard._scan_blocked_until.clear()
        self.clock = 1000.0
        self.tunnel_active = False
        self.patches = [
            patch.dict(app_state.runtime_settings._values, {
                "scan_block_threshold": 3,
                "scan_detect_window_seconds": 60,
                "scan_block_duration_seconds": 300,
            }),
            patch.object(config, "TRUSTED_PROXY_IPS", set()),
            patch.object(ngrok_manager, "is_active", lambda: self.tunnel_active),
            patch.object(rate_limits, "code_request_log", defaultdict(list)),
            patch.object(request_security, "_forwarded_ip_warning_logged", False),
            *(patch.object(module, "time", SimpleNamespace(monotonic=lambda: self.clock, time=time.time))
              for module in (middleware, pickup_codes, rate_limits)),
        ]
        for item in self.patches:
            item.start()
        self.tokens = []
        self.client = TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 50000))

    def tearDown(self):
        self.client.close()
        for token in self.tokens:
            auth.destroy_session(token)
        for item in reversed(self.patches):
            item.stop()
        scan_guard._scan_request_log.clear()
        scan_guard._scan_blocked_until.clear()

    def admin_view(self, headers):
        token = auth.create_session("admin")
        self.tokens.append(token)
        self.client.cookies.set(config.SESSION_COOKIE_NAME, token)
        response = self.client.get(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, headers=headers)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def scan_until_blocked(self, visitor):
        self.client.cookies.clear()  # 訪客沒有登入；已登入的管理員不計數
        for _ in range(3):
            response = self.client.get("/.env", headers=ngrok_headers(visitor))
        self.assertEqual(response.status_code, 429)

    def test_without_trust_every_visitor_is_loopback_and_admin_is_warned(self):
        with self.assertLogs("app", "WARNING") as logs:
            data = self.admin_view(ngrok_headers(VISITOR))
        self.assertEqual(data["client_ip"], "127.0.0.1")
        self.assertFalse(data["direct_local"])
        self.assertTrue(data["forwarded_ip_ignored"])
        self.assertTrue(any("TRUSTED_PROXY_IPS" in line for line in logs.output))

        # 一個掃描機器人就把所有經 ngrok 進來的人擋住，這是要修的問題
        self.scan_until_blocked(VISITOR)
        self.assertEqual(self.client.get("/", headers=ngrok_headers(OTHER_VISITOR)).status_code, 429)

    def test_trusted_loopback_uses_ngrok_appended_ip_and_ignores_spoofed_value(self):
        with patch.object(config, "TRUSTED_PROXY_IPS", {"127.0.0.1", "::1"}):
            data = self.admin_view(ngrok_headers(VISITOR, spoofed="10.0.0.1"))
            self.assertEqual(data["client_ip"], VISITOR)
            self.assertFalse(data["forwarded_ip_ignored"])
            # 客人偽造 loopback 也沒用，取的是 ngrok 附加在最後的值
            self.assertEqual(self.admin_view(ngrok_headers(VISITOR, spoofed="127.0.0.1"))["client_ip"], VISITOR)

            self.scan_until_blocked(VISITOR)
            self.assertEqual(self.client.get("/", headers=ngrok_headers(OTHER_VISITOR)).status_code, 200)
            self.assertEqual(set(scan_guard._scan_blocked_until), {VISITOR})

    def test_app_managed_tunnel_trusts_loopback_automatically(self):
        self.tunnel_active = True
        data = self.admin_view(ngrok_headers(VISITOR, spoofed="203.0.113.9"))
        self.assertEqual(data["client_ip"], VISITOR)
        self.assertFalse(data["forwarded_ip_ignored"])
        self.assertFalse(data["direct_local"])

        self.scan_until_blocked(VISITOR)
        self.assertEqual(self.client.get("/", headers=ngrok_headers(OTHER_VISITOR)).status_code, 200)

    def test_direct_local_rescue_still_works_while_tunnel_runs(self):
        self.tunnel_active = True
        data = self.admin_view({})
        self.assertTrue(data["direct_local"])
        self.assertEqual(data["client_ip"], "127.0.0.1")
        self.assertFalse(data["forwarded_ip_ignored"])

        # ngrok 一定帶 X-Forwarded-For，所以經 ngrok 的請求不會被當成本機救援
        for headers in (ngrok_headers(VISITOR), ngrok_headers(VISITOR, spoofed="127.0.0.1")):
            self.assertFalse(self.admin_view(headers)["direct_local"])

    def test_auto_trust_does_not_apply_to_remote_connections(self):
        self.tunnel_active = True
        client = TestClient(main.app, client=("203.0.113.5", 50000))
        token = auth.create_session("admin")
        self.tokens.append(token)
        client.cookies.set(config.SESSION_COOKIE_NAME, token)
        data = client.get(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE, headers=ngrok_headers(VISITOR)).json()
        client.close()
        self.assertEqual(data["client_ip"], "203.0.113.5")
        self.assertFalse(data["forwarded_ip_ignored"])


if __name__ == "__main__":
    unittest.main()
