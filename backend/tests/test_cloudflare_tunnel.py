"""Cloudflare Tunnel（cloudflared）：後台設定、子程序管理與經通道轉送時的客人 IP。

cloudflared 從本機 loopback 連進服務：X-Forwarded-For 保留客人自己送的值並在最後「附加」真實 IP，
另送 Cf-Connecting-Ip（只有真實 IP）。見 Cloudflare「HTTP headers」文件與 cloudflared issue #1426。
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import time
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import (
    app_state, auth, cloudflared_manager, config, connection_settings, main, ngrok_manager, rate_limits,
    request_security, scan_guard, schemas, step_up,
)
from app.routes import cloudflare as cloudflare_routes, ngrok as ngrok_routes, system as system_routes
from mfa_helpers import operator_session

VISITOR = "198.51.100.4"
OTHER_VISITOR = "198.51.100.5"


def cloudflare_headers(visitor, spoofed_xff=None, cf_ip=None):
    forwarded_for = f"{spoofed_xff}, {visitor}" if spoofed_xff else visitor
    return {
        "X-Forwarded-For": forwarded_for,
        "X-Forwarded-Proto": "https",
        "Cf-Connecting-Ip": cf_ip or visitor,
        "Cf-Ray": "8f00000000000000-TPE",
    }


class CloudflareClientIpTests(unittest.TestCase):
    def setUp(self):
        scan_guard._scan_request_log.clear()
        scan_guard._scan_blocked_until.clear()
        self.running = True
        self.patches = [
            patch.dict(app_state.runtime_settings._values, {
                "scan_block_threshold": 3,
                "scan_detect_window_seconds": 60,
                "scan_block_duration_seconds": 300,
            }),
            patch.object(config, "TRUSTED_PROXY_IPS", set()),
            patch.object(ngrok_manager, "is_active", lambda: False),
            patch.object(cloudflared_manager, "is_running", lambda: self.running),
            patch.object(rate_limits, "code_request_log", defaultdict(list)),
            patch.object(request_security, "_forwarded_ip_warning_logged", True),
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

    def test_running_tunnel_reads_real_visitor_ip(self):
        data = self.admin_view(cloudflare_headers(VISITOR))
        self.assertEqual(data["client_ip"], VISITOR)
        self.assertFalse(data["forwarded_ip_ignored"])
        self.assertFalse(data["direct_local"])

    def test_spoofed_forwarded_for_is_ignored(self):
        # 客人自己填的 X-Forwarded-For 在前面，cloudflared 附加的真實 IP 在最後
        for spoofed in ("10.0.0.1", "127.0.0.1"):
            self.assertEqual(self.admin_view(cloudflare_headers(VISITOR, spoofed_xff=spoofed))["client_ip"], VISITOR)

    def test_spoofed_cf_header_cannot_override_forwarded_for(self):
        # 同一台機器若還有其他轉送者（例如另外的 ngrok），客人可以自己帶 Cf-Connecting-Ip；
        # 有 X-Forwarded-For 時一律以它為準
        headers = {"X-Forwarded-For": VISITOR, "Cf-Connecting-Ip": "203.0.113.77"}
        self.assertEqual(self.admin_view(headers)["client_ip"], VISITOR)

    def test_cf_header_used_when_forwarded_for_removed(self):
        self.assertEqual(self.admin_view({"Cf-Connecting-Ip": VISITOR})["client_ip"], VISITOR)
        self.assertEqual(self.admin_view({"Cf-Connecting-Ip": "2001:db8::5"})["client_ip"], "2001:db8::5")
        self.assertEqual(self.admin_view({"Cf-Connecting-Ip": "not-an-ip"})["client_ip"], "127.0.0.1")

    def test_cf_header_not_trusted_when_tunnel_stopped(self):
        self.running = False
        data = self.admin_view({"Cf-Connecting-Ip": "203.0.113.77"})
        self.assertEqual(data["client_ip"], "127.0.0.1")
        self.assertTrue(data["forwarded_ip_ignored"])
        data = self.admin_view(cloudflare_headers(VISITOR))
        self.assertEqual(data["client_ip"], "127.0.0.1")

    def test_cf_header_from_remote_peer_is_ignored(self):
        client = TestClient(main.app, client=("192.0.2.10", 50000))
        try:
            token = auth.create_session("admin")
            self.tokens.append(token)
            client.cookies.set(config.SESSION_COOKIE_NAME, token)
            data = client.get(config.API_ADMIN_SYSTEM_SETTINGS_ROUTE,
                              headers={"Cf-Connecting-Ip": "203.0.113.77"}).json()
        finally:
            client.close()
        self.assertEqual(data["client_ip"], "192.0.2.10")

    def test_cloudflare_headers_are_never_direct_local(self):
        self.assertFalse(self.admin_view({"Cf-Connecting-Ip": VISITOR})["direct_local"])
        self.assertFalse(self.admin_view({"Cf-Ray": "abc"})["direct_local"])
        self.assertTrue(self.admin_view({})["direct_local"])

    def test_scanner_block_only_hits_that_visitor(self):
        for _ in range(3):
            response = self.client.get("/.env", headers=cloudflare_headers(VISITOR))
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.client.get("/", headers=cloudflare_headers(OTHER_VISITOR)).status_code, 200)
        self.assertEqual(set(scan_guard._scan_blocked_until), {VISITOR})


class NormalizeTests(unittest.TestCase):
    def test_token_accepts_pasted_install_command(self):
        token = "eyJhIjoiMTIzIiwidCI6ImFiYyIsInMiOiJ4eXoifQ=="
        self.assertEqual(cloudflared_manager.normalize_token(token), token)
        self.assertEqual(cloudflared_manager.normalize_token(f"sudo cloudflared service install {token}"), token)
        self.assertEqual(cloudflared_manager.normalize_token(f"cloudflared tunnel run --token {token}"), token)
        self.assertIsNone(cloudflared_manager.normalize_token("  "))
        for bad in ("abc;rm -rf /", "a\nb$c" * 5, "x" * 5000, "short"):
            with self.assertRaises(ValueError):
                cloudflared_manager.normalize_token(bad)

    def test_hostname(self):
        self.assertEqual(cloudflared_manager.normalize_hostname(" https://Photo.Example.com/x "), "photo.example.com")
        self.assertIsNone(cloudflared_manager.normalize_hostname(""))
        for bad in ("localhost", "a b.com", "foo.com:8080"):
            with self.assertRaises(ValueError):
                cloudflared_manager.normalize_hostname(bad)


FAKE_CLOUDFLARED = textwrap.dedent('''\
    import os, sys, time
    args = sys.argv[1:]
    log = os.environ.get("FAKE_CF_ARGS_LOG")
    if log:
        with open(log, "w") as f:
            f.write(" ".join(args) + "\\n" + os.environ.get("TUNNEL_TOKEN", ""))
    if args == ["--version"]:
        print("cloudflared version 2026.12.0 (built 2026-12-03)")
        sys.exit(0)
    behaviour = os.environ.get("FAKE_CF_BEHAVIOUR", "ok")
    def out(line):
        print("2026-12-12T00:00:00Z " + line, flush=True)
    if behaviour == "bad-token":
        print("Provided Tunnel token is not valid.", flush=True)
        sys.exit(255)
    if behaviour.startswith("refuse"):
        # trycloudflare 拒絕：cloudflared 印出沒有時間與等級的裸行後立刻結束
        counter = os.environ["FAKE_CF_COUNTER"]
        count = int(open(counter).read() or 0) if os.path.exists(counter) else 0
        open(counter, "w").write(str(count + 1))
        if behaviour == "refuse-always" or count == 0:
            out("INF Requesting new quick Tunnel on trycloudflare.com...")
            print("status 429: [1015] You are being rate limited", flush=True)
            sys.exit(1)
    if behaviour == "dns-fail":
        out("INF Requesting new quick Tunnel on trycloudflare.com...")
        print('failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": dial tcp: '
              'lookup api.trycloudflare.com: no such host', flush=True)
        sys.exit(1)
    if "--url" in args:
        out("INF Requesting new quick Tunnel on trycloudflare.com...")
        out("INF |  https://quiet-snow-example.trycloudflare.com                    |")
    else:
        out("INF Starting tunnel tunnelID=11111111-2222-3333-4444-555555555555")
        if behaviour != "no-hostname":
            out('INF Updated to new configuration config="{\\\\"ingress\\\\":[{\\\\"hostname\\\\":\\\\"photo.example.com\\\\", '
                '\\\\"service\\\\":\\\\"http://localhost:8000\\\\"}, {\\\\"service\\\\":\\\\"http_status:404\\\\"}]}" version=1')
    if "--metrics" in args:
        # 與真的 cloudflared 相同：/ready 有連線時回 200，斷線時回 503
        import http.server, threading
        down = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "edge-down")
        class Ready(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(503 if os.path.exists(down) else 200)
                self.end_headers()
            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Ready)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        out(f"INF Starting metrics server on 127.0.0.1:{server.server_port}/metrics")
    out("INF Registered tunnel connection connIndex=0 location=tpe01 protocol=quic")
    while True:
        time.sleep(0.2)
''')


@unittest.skipIf(os.name == "nt", "假的 cloudflared 以 shebang 腳本執行")
class CloudflaredProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bin_dir = Path(self.temp.name)
        fake = self.bin_dir / "cloudflared"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_CLOUDFLARED, encoding="utf-8")
        fake.chmod(0o755)
        self.args_log = self.bin_dir / "args.log"
        self.env = patch.dict(os.environ, {"CLOUDFLARED_PATH": str(fake), "FAKE_CF_ARGS_LOG": str(self.args_log)})
        self.env.start()

    def tearDown(self):
        cloudflared_manager.stop()
        self.env.stop()
        self.temp.cleanup()

    def test_binary_found_and_version(self):
        path = cloudflared_manager.find_binary()
        self.assertIsNotNone(path)
        self.assertEqual(cloudflared_manager.binary_version(path), "2026.12.0")

    def test_quick_tunnel_gets_trycloudflare_url(self):
        state = cloudflared_manager.start(8123, "quick")
        self.assertTrue(state["active"])
        self.assertEqual(state["public_url"], "https://quiet-snow-example.trycloudflare.com")
        self.assertIn("--url http://127.0.0.1:8123", self.args_log.read_text())
        cloudflared_manager.stop()
        self.assertFalse(cloudflared_manager.is_running())
        self.assertIsNone(cloudflared_manager.get_tunnel_url())

    def test_lost_edge_connection_is_not_reported_as_connected(self):
        cloudflared_manager.start(8000, "quick")
        cloudflared_manager.refresh_connection()
        self.assertTrue(cloudflared_manager.is_active())
        (self.bin_dir / "edge-down").touch()
        cloudflared_manager.refresh_connection()
        state = cloudflared_manager.status()
        self.assertFalse(state["active"])
        self.assertTrue(state["reconnecting"])
        self.assertFalse(state["starting"])
        # cloudflared 會以同一個網址重新連上，程序不重啟
        self.assertEqual(state["public_url"], "https://quiet-snow-example.trycloudflare.com")
        (self.bin_dir / "edge-down").unlink()
        cloudflared_manager.refresh_connection()
        self.assertTrue(cloudflared_manager.is_active())

    def test_stop_cancels_waiting_retry(self):
        with self.refuse_env("refuse-always"), patch.object(cloudflared_manager, "QUICK_RETRY_DELAYS_SECONDS", (30, 30)):
            timer = threading.Timer(1.0, cloudflared_manager.stop)
            timer.start()
            started = time.monotonic()
            with self.assertRaises(cloudflared_manager.CloudflaredError):
                cloudflared_manager.start(8000, "quick")
            timer.join()
        self.assertLess(time.monotonic() - started, 15)

    def test_named_tunnel_token_not_on_command_line_and_hostname_from_ingress(self):
        state = cloudflared_manager.start(8000, "token", token="secret-token-value")
        self.assertEqual(state["public_url"], "https://photo.example.com")
        self.assertEqual(state["ingress_hostnames"], ["photo.example.com"])
        cmdline, env_token = self.args_log.read_text().split("\n", 1)
        self.assertNotIn("secret-token-value", cmdline)
        self.assertEqual(env_token, "secret-token-value")
        self.assertIsNone(cloudflared_manager.ingress_port_mismatch(8000))
        self.assertEqual(cloudflared_manager.ingress_port_mismatch(9000), "http://localhost:8000")

    def test_named_tunnel_hostname_setting_wins(self):
        state = cloudflared_manager.start(8000, "token", token="t0k3n", hostname="booth.example.org")
        self.assertEqual(state["public_url"], "https://booth.example.org")

    def test_named_tunnel_without_hostname(self):
        with patch.dict(os.environ, {"FAKE_CF_BEHAVIOUR": "no-hostname"}), \
                patch.object(cloudflared_manager, "HOSTNAME_WAIT_SECONDS", 0.3):
            state = cloudflared_manager.start(8000, "token", token="t0k3n")
        self.assertTrue(state["active"])
        self.assertIsNone(state["public_url"])

    def test_bad_token_reports_cloudflared_message(self):
        with patch.dict(os.environ, {"FAKE_CF_BEHAVIOUR": "bad-token"}):
            with self.assertRaises(cloudflared_manager.CloudflaredError) as ctx:
                cloudflared_manager.start(8000, "token", token="bad")
        self.assertIn("token is not valid", str(ctx.exception))
        self.assertFalse(cloudflared_manager.is_running())

    def refuse_env(self, behaviour):
        return patch.dict(os.environ, {"FAKE_CF_BEHAVIOUR": behaviour,
                                       "FAKE_CF_COUNTER": str(self.bin_dir / "count")})

    def test_quick_tunnel_retries_when_cloudflare_rate_limits(self):
        with self.refuse_env("refuse-once"), \
                patch.object(cloudflared_manager, "QUICK_RETRY_DELAYS_SECONDS", (0.1, 0.1)), \
                self.assertLogs(cloudflared_manager.logger, "WARNING") as logs:
            state = cloudflared_manager.start(8000, "quick")
        self.assertEqual(state["public_url"], "https://quiet-snow-example.trycloudflare.com")
        self.assertEqual((self.bin_dir / "count").read_text(), "2")
        self.assertTrue(any("rate limited" in line for line in logs.output))

    def test_failure_is_kept_for_the_admin_page_and_system_log(self):
        with self.refuse_env("refuse-always"), \
                patch.object(cloudflared_manager, "QUICK_RETRY_DELAYS_SECONDS", (0.1, 0.1)), \
                self.assertLogs(cloudflared_manager.logger, "WARNING") as logs:
            with self.assertRaises(cloudflared_manager.CloudflaredError) as ctx:
                cloudflared_manager.start(8000, "quick")
        self.assertIn("rate limited", str(ctx.exception))
        self.assertEqual((self.bin_dir / "count").read_text(), "3")  # 共試 3 次
        state = cloudflared_manager.status()
        self.assertFalse(state["active"])
        self.assertIn("rate limited", state["last_error"])
        self.assertIn("status 429: [1015] You are being rate limited", cloudflared_manager.recent_output())
        self.assertTrue(any("cloudflared: status 429" in line for line in logs.output))

    def test_network_error_is_not_retried(self):
        with self.refuse_env("dns-fail"):
            with self.assertRaises(cloudflared_manager.CloudflaredError) as ctx:
                cloudflared_manager.start(8000, "quick")
        self.assertIn("no such host", str(ctx.exception))
        self.assertIn("no such host", cloudflared_manager.status()["last_error"])

    def test_missing_binary(self):
        with patch.dict(os.environ, {"CLOUDFLARED_PATH": str(self.bin_dir / "nope")}):
            with self.assertRaises(cloudflared_manager.CloudflaredError):
                cloudflared_manager.start(8000, "quick")


class CloudflareAdminApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        auth._sessions.clear()
        auth.init(Path(self.temp.name) / "accounts.json")
        auth._save_accounts([])
        for name in ("admin", "alice"):
            auth.add_account(name, "password1234")
        self.tokens = {n: operator_session(n) for n in ("admin", "alice")}
        self.permit = step_up.ScopePermit(self.tokens["admin"], step_up.CONNECTIONS)
        self.config_file = Path(self.temp.name) / "cloudflare_tunnel.json"
        self.patches = [
            patch.object(config, "CLOUDFLARE_CONFIG_FILE", self.config_file),
            patch.object(config, "TUNNEL_STATE_FILE", Path(self.temp.name) / "tunnel_state.json"),
            patch.dict(os.environ, {}, clear=False),
        ]
        for item in self.patches:
            item.start()
        os.environ.pop("CLOUDFLARE_TUNNEL_TOKEN", None)
        os.environ.pop("CLOUDFLARE_TUNNEL_HOSTNAME", None)

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        auth._sessions.clear()
        self.temp.cleanup()

    async def test_only_admin_can_change_config(self):
        with self.assertRaises(HTTPException) as ctx:
            await cloudflare_routes.save_cloudflare_config(schemas.CloudflareConfigRequest(mode="quick"), self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_save_keeps_token_when_blank_and_validates(self):
        await cloudflare_routes.save_cloudflare_config(schemas.CloudflareConfigRequest(
            mode="token", token="cloudflared service install abcDEF123abcDEF123abc==", hostname="https://Photo.Example.com/"),
            self.tokens["admin"], self.permit)
        saved = json.loads(self.config_file.read_text())
        self.assertEqual(saved, {"mode": "token", "token": "abcDEF123abcDEF123abc==", "hostname": "photo.example.com"})
        result = await cloudflare_routes.save_cloudflare_config(schemas.CloudflareConfigRequest(mode="quick"), self.tokens["admin"], self.permit)
        self.assertTrue(result["has_token"])
        self.assertEqual(json.loads(self.config_file.read_text())["token"], "abcDEF123abcDEF123abc==")
        self.assertNotIn("hostname", json.loads(self.config_file.read_text()))
        with self.assertRaises(HTTPException) as ctx:
            await cloudflare_routes.save_cloudflare_config(schemas.CloudflareConfigRequest(mode="token", hostname="bad host"),
                                              self.tokens["admin"], self.permit)
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_env_token_wins(self):
        self.config_file.write_text(json.dumps({"token": "fromfile-token-0123456789"}))
        os.environ["CLOUDFLARE_TUNNEL_TOKEN"] = "fromenv-token-0123456789"
        self.assertEqual(connection_settings.cloudflare_settings(), ("token", "fromenv-token-0123456789", None))
        self.assertIn("fromenv-token-0123456789", app_state._log_secret_values())

    async def test_token_mode_requires_token(self):
        self.config_file.write_text(json.dumps({"mode": "token"}))
        request = SimpleNamespace(scope={"server": ("127.0.0.1", 8000)})
        with patch.object(ngrok_manager, "is_active", lambda: False):
            with self.assertRaises(HTTPException) as ctx:
                await cloudflare_routes.start_cloudflare(request, self.tokens["admin"], self.permit)
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_ngrok_and_cloudflare_are_exclusive(self):
        request = SimpleNamespace(scope={"server": ("127.0.0.1", 8000)})
        with patch.object(ngrok_manager, "is_active", lambda: True):
            with self.assertRaises(HTTPException) as ctx:
                await cloudflare_routes.start_cloudflare(request, self.tokens["admin"], self.permit)
        self.assertEqual(ctx.exception.status_code, 409)
        with patch.object(cloudflared_manager, "is_running", lambda: True):
            with self.assertRaises(HTTPException) as ctx:
                await ngrok_routes.start_ngrok(schemas.NgrokStartRequest(), request, self.tokens["admin"], self.permit)
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_public_url_and_origin_follow_cloudflare(self):
        with patch.object(ngrok_manager, "is_active", lambda: False), \
                patch.object(cloudflared_manager, "get_tunnel_url", lambda: "https://photo.example.com"):
            self.assertEqual(connection_settings.get_public_base_url(), "https://photo.example.com")
            self.assertEqual((await system_routes.get_ngrok_url_public())["public_url"], "https://photo.example.com")
            request = SimpleNamespace(headers={"origin": "https://photo.example.com"},
                                      client=SimpleNamespace(host="127.0.0.1"),
                                      url=SimpleNamespace(hostname="photo.example.com", scheme="https", netloc="photo.example.com"))
            self.assertTrue(request_security.origin_allowed(request, []))

    def test_config_is_sensitive_backup_data(self):
        self.assertIn(self.config_file.name, config.BACKUP_SENSITIVE_FILES)


class _Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class InstallBinaryTests(unittest.TestCase):
    URL = "https://github.com/cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-linux-amd64"

    def fake_urlopen(self, payload, digest):
        def urlopen(request, timeout=None):
            if request.full_url == cloudflared_manager.RELEASE_API_URL:
                return _Body(json.dumps({"tag_name": "2026.12.0", "assets": [{
                    "name": "cloudflared-linux-amd64", "browser_download_url": self.URL, "digest": digest,
                }]}).encode())
            self.assertEqual(request.full_url, self.URL)
            return _Body(payload)
        return urlopen

    def run_install(self, payload, digest):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        bin_dir = Path(temp.name) / "bin"
        with patch.object(cloudflared_manager, "download_asset_name", lambda: "cloudflared-linux-amd64"), \
                patch.object(cloudflared_manager.urllib.request, "urlopen", self.fake_urlopen(payload, digest)):
            try:
                return bin_dir, cloudflared_manager.install_binary(bin_dir)
            except cloudflared_manager.CloudflaredError as exc:
                return bin_dir, exc

    def test_verified_download_is_installed(self):
        payload = b"\x7fELF fake binary"
        _, path = self.run_install(payload, "sha256:" + hashlib.sha256(payload).hexdigest())
        self.assertEqual(Path(path).read_bytes(), payload)
        self.assertEqual(Path(path).name, "cloudflared.exe" if os.name == "nt" else "cloudflared")

    def test_digest_mismatch_leaves_nothing(self):
        bin_dir, result = self.run_install(b"tampered", "sha256:" + "0" * 64)
        self.assertIsInstance(result, cloudflared_manager.CloudflaredError)
        self.assertEqual(list(bin_dir.iterdir()), [])  # 不留下半成品

    def test_missing_digest_is_refused(self):
        bin_dir, result = self.run_install(b"unverified", None)
        self.assertIsInstance(result, cloudflared_manager.CloudflaredError)
        self.assertFalse(bin_dir.exists())


if __name__ == "__main__":
    unittest.main()
