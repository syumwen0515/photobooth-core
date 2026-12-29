import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app import auth, config, connection_settings, mfa_tickets, ngrok_manager, ngrok_policy, schemas, settings_cli, tunnels
from app.routes import ngrok as ngrok_routes
from app.ngrok_policy import PolicyValidationError, parse_policy
from mfa_helpers import confirmation, next_code, operator_session

VALID = """# 註解會保留
on_http_request:
  - name: block php
    expressions:
      - "req.url.path.endsWith('.php')"
    actions:
      - type: deny
        config:
          status_code: 404
"""


class ParsePolicyTests(unittest.TestCase):
    def test_empty_or_comment_only_means_no_policy(self):
        for text in ("", "   \n", "# nothing\n", "on_http_request: []\n", "on_http_request:\n"):
            self.assertIsNone(parse_policy(text), text)

    def test_valid_policy(self):
        policy = parse_policy(VALID)
        self.assertEqual(policy["on_http_request"][0]["actions"][0]["type"], "deny")

    def test_all_templates_are_valid(self):
        for tpl in ngrok_policy.TEMPLATES:
            self.assertIsNotNone(parse_policy(tpl["yaml"]), tpl["id"])

    def test_rejects_bad_structures(self):
        cases = {
            "on_http_request: [": "YAML",
            "- a\n- b\n": "最上層",
            "on_request: []\n": "不認得的階段",
            "on_http_request: {}\n": "規則清單",
            "on_http_request:\n  - name: x\n": "actions",
            "on_http_request:\n  - actions: [{config: {}}]\n": "type",
            "on_http_request:\n  - actions: [{type: deny, extra: 1}]\n": "不認得的欄位",
            "on_http_request:\n  - actions: [{type: deny, config: [1]}]\n": "config",
            "on_http_request:\n  - expressions: \"a\"\n    actions: [{type: deny}]\n": "expressions",
            "on_http_request:\n  - foo: 1\n    actions: [{type: deny}]\n": "不認得的欄位",
            "on_http_request:\n  - name: 2024-01-01\n    actions: [{type: deny}]\n": "name",
        }
        for text, hint in cases.items():
            with self.assertRaises(PolicyValidationError, msg=text) as ctx:
                parse_policy(text)
            self.assertIn(hint, str(ctx.exception), text)

    def test_rejects_unserialisable_values(self):
        text = "on_http_request:\n  - actions: [{type: deny, config: {when: 2024-01-01}}]\n"
        with self.assertRaises(PolicyValidationError):
            parse_policy(text)

    def test_rejects_aliases(self):
        text = "on_http_request:\n  - &r\n    actions: [{type: deny}]\n  - *r\n"
        with self.assertRaises(PolicyValidationError) as ctx:
            parse_policy(text)
        self.assertIn("錨點", str(ctx.exception))

    def test_rejects_python_tags(self):
        with self.assertRaises(PolicyValidationError):
            parse_policy("on_http_request: !!python/object/apply:os.system ['id']\n")

    def test_size_limit(self):
        with self.assertRaises(PolicyValidationError):
            parse_policy("#" * (ngrok_policy.NGROK_TRAFFIC_POLICY_MAX_BYTES + 1))

    def test_save_keeps_text_and_empty_removes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.yml"
            ngrok_policy.save_policy_text(VALID.replace("\n", "\r\n"), path)
            self.assertEqual(path.read_text(encoding="utf-8"), VALID)
            self.assertIsNotNone(ngrok_policy.load_policy(path))
            ngrok_policy.save_policy_text("  ", path)
            self.assertFalse(path.exists())
            self.assertIsNone(ngrok_policy.load_policy(path))

    def test_invalid_text_not_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.yml"
            with self.assertRaises(PolicyValidationError):
                ngrok_policy.save_policy_text("on_x: []", path)
            self.assertFalse(path.exists())


class TunnelPolicyTests(unittest.TestCase):
    def test_start_tunnel_sends_policy_object(self):
        from pyngrok import conf, ngrok

        calls = []

        def fake_connect(port, proto, **opts):
            calls.append(opts)
            return SimpleNamespace(public_url="https://photo.example.com")

        policy = parse_policy(VALID)
        with patch.object(conf.get_default(), "config_version", "3"), \
                patch.object(ngrok, "connect", side_effect=fake_connect), \
                patch.object(ngrok_manager, "_tunnel", None):
            ngrok_manager.start_tunnel(8000, domain="photo.example.com", traffic_policy=policy)
            self.assertEqual(ngrok_manager._tunnel_options, {"url": "https://photo.example.com"})
        self.assertEqual(calls, [{"url": "https://photo.example.com", "traffic_policy": policy}])

    def test_start_tunnel_without_policy_sends_nothing_extra(self):
        from pyngrok import conf, ngrok

        calls = []

        def fake_connect(port, proto, **opts):
            calls.append(opts)
            return SimpleNamespace(public_url="https://abc.ngrok-free.app")

        with patch.object(conf.get_default(), "config_version", "3"), \
                patch.object(ngrok, "connect", side_effect=fake_connect), \
                patch.object(ngrok_manager, "_tunnel", None):
            ngrok_manager.start_tunnel(8000, traffic_policy=None)
        self.assertEqual(calls, [{}])

    def _fake_tunnel(self, config_version="3"):
        return SimpleNamespace(
            name="pyngrok-default-api",
            public_url="https://photo.example.com",
            api_url="http://127.0.0.1:4040",
            upstream={"url": "http://localhost:8000", "protocol": "http1"},
            pyngrok_config=SimpleNamespace(config_version=config_version, request_timeout=4),
        )

    def test_live_update_replaces_whole_endpoint(self):
        from pyngrok import ngrok

        requests = []

        def fake_request(url, method="GET", data=None, **kwargs):
            requests.append((url, method, data))
            return {}

        policy = parse_policy(VALID)
        with patch.object(ngrok_manager, "_tunnel", self._fake_tunnel()), \
                patch.object(ngrok_manager, "_tunnel_options", {"url": "https://photo.example.com"}), \
                patch.object(ngrok, "api_request", side_effect=fake_request):
            ngrok_manager.update_traffic_policy(policy)
            ngrok_manager.update_traffic_policy(None)
        url, method, body = requests[0]
        self.assertEqual((url, method), ("http://127.0.0.1:4040/api/endpoints", "PUT"))
        self.assertEqual(body["name"], "pyngrok-default-api")
        self.assertEqual(body["url"], "https://photo.example.com")
        self.assertEqual(body["upstream"]["url"], "http://localhost:8000")
        self.assertEqual(body["traffic_policy"], policy)
        self.assertNotIn("traffic_policy", requests[1][2])

    def test_live_update_reports_agent_error(self):
        from pyngrok import ngrok, exception

        error = exception.PyngrokNgrokHTTPError(
            "ngrok client exception, API returned 400", "http://x", 400, "Bad Request", {},
            '{"error_code":102,"status_code":400,"msg":"invalid tunnel configuration",'
            '"details":{"err":"action type \\"nope\\" is not supported"}}',
        )
        with patch.object(ngrok_manager, "_tunnel", self._fake_tunnel()), \
                patch.object(ngrok, "api_request", side_effect=error):
            with self.assertRaises(RuntimeError) as ctx:
                ngrok_manager.update_traffic_policy(parse_policy(VALID))
        self.assertIn('action type "nope" is not supported', str(ctx.exception))

    def test_live_update_needs_endpoints_api(self):
        with patch.object(ngrok_manager, "_tunnel", self._fake_tunnel("2")):
            with self.assertRaises(RuntimeError):
                ngrok_manager.update_traffic_policy(None)
        with patch.object(ngrok_manager, "_tunnel", None):
            with self.assertRaises(RuntimeError):
                ngrok_manager.update_traffic_policy(None)


class TrafficPolicyApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        tmp = Path(self.temp_dir.name)
        self.policy_file = tmp / "ngrok_traffic_policy.yml"
        auth._sessions.clear()
        auth.init(tmp / "accounts.json")
        auth._save_accounts([])
        for name in ("admin", "alice"):
            auth.add_account(name, "password1234")
        self.tokens = {n: operator_session(n) for n in ("admin", "alice")}
        auth._failed_logins.clear()
        self.patches = [
            patch.object(config, "NGROK_TRAFFIC_POLICY_FILE", self.policy_file),
            patch.object(tunnels, "_leftovers", []), patch.object(tunnels, "_process", None),  # 其他測試的假通道可能留下紀錄
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        auth._sessions.clear()
        auth._failed_logins.clear()
        self.temp_dir.cleanup()

    async def test_admin_only(self):
        req = schemas.NgrokTrafficPolicySaveRequest(yaml=VALID, password="password1234")
        for call in (
            ngrok_routes.get_ngrok_traffic_policy(pb_session=self.tokens["alice"]),
            ngrok_routes.validate_ngrok_traffic_policy(req, pb_session=self.tokens["alice"]),
            ngrok_routes.save_ngrok_traffic_policy(req, pb_session=self.tokens["alice"]),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await call
            self.assertEqual(ctx.exception.status_code, 403)
        self.assertFalse(self.policy_file.exists())

    async def test_save_requires_password_and_valid_yaml(self):
        with self.assertRaises(mfa_tickets.MfaError) as ctx:
            await ngrok_routes.save_ngrok_traffic_policy(
                schemas.NgrokTrafficPolicySaveRequest(yaml=VALID, password="wrong-password", code=next_code()), pb_session=self.tokens["admin"],
                verification=confirmation(self.tokens["admin"]))
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (403, "wrong_password"))
        with self.assertRaises(HTTPException) as ctx:
            await ngrok_routes.save_ngrok_traffic_policy(
                schemas.NgrokTrafficPolicySaveRequest(yaml=VALID), pb_session=self.tokens["admin"],
                verification=confirmation(self.tokens["admin"]))
        self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(HTTPException) as ctx:
            await ngrok_routes.save_ngrok_traffic_policy(
                schemas.NgrokTrafficPolicySaveRequest(yaml="on_x: []", password="password1234", code=next_code()), pb_session=self.tokens["admin"],
                verification=confirmation(self.tokens["admin"]))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertFalse(self.policy_file.exists())

    async def test_save_while_stopped_and_read_back(self):
        with patch.object(ngrok_manager, "is_active", return_value=False):
            res = await ngrok_routes.save_ngrok_traffic_policy(
                schemas.NgrokTrafficPolicySaveRequest(yaml=VALID, password="password1234", code=next_code()), pb_session=self.tokens["admin"],
                verification=confirmation(self.tokens["admin"]))
            self.assertIsNone(res["applied"])
            self.assertEqual(res["summary"], {"enabled": True, "rules": 1, "actions": ["deny"]})
            got = await ngrok_routes.get_ngrok_traffic_policy(pb_session=self.tokens["admin"])
        self.assertEqual(got["yaml"], VALID)
        self.assertIsNone(got["error"])
        self.assertTrue(got["templates"])

    async def test_save_while_running_applies_live(self):
        with patch.object(ngrok_manager, "is_active", return_value=True), \
                patch.object(ngrok_manager, "update_traffic_policy") as update:
            res = await ngrok_routes.save_ngrok_traffic_policy(
                schemas.NgrokTrafficPolicySaveRequest(yaml=VALID, password="password1234", code=next_code()), pb_session=self.tokens["admin"],
                verification=confirmation(self.tokens["admin"]))
        self.assertTrue(res["applied"])
        update.assert_called_once_with(parse_policy(VALID))

    async def test_live_failure_still_saves(self):
        with patch.object(ngrok_manager, "is_active", return_value=True), \
                patch.object(ngrok_manager, "update_traffic_policy", side_effect=RuntimeError("ngrok 拒絕更新: plan")):
            res = await ngrok_routes.save_ngrok_traffic_policy(
                schemas.NgrokTrafficPolicySaveRequest(yaml=VALID, password="password1234", code=next_code()), pb_session=self.tokens["admin"],
                verification=confirmation(self.tokens["admin"]))
        self.assertIs(res["applied"], False)
        self.assertIn("plan", res["apply_error"])
        self.assertTrue(self.policy_file.exists())

    async def test_start_refuses_broken_saved_policy(self):
        self.policy_file.write_text("on_x: []\n", encoding="utf-8")
        req = SimpleNamespace(scope={"server": ("127.0.0.1", 8000)})
        with patch.object(connection_settings, "load_ngrok_token", return_value="tok"), \
                patch.object(ngrok_manager, "start_tunnel") as start:
            with self.assertRaises(HTTPException) as ctx:
                await ngrok_routes.start_ngrok(
                    schemas.NgrokStartRequest(), req, pb_session=self.tokens["admin"], permit=auth.SessionPermit(self.tokens["admin"]))
        self.assertEqual(ctx.exception.status_code, 400)
        start.assert_not_called()

    async def test_start_passes_saved_policy(self):
        self.policy_file.write_text(VALID, encoding="utf-8")
        req = SimpleNamespace(scope={"server": ("127.0.0.1", 8000)})
        with patch.object(connection_settings, "load_ngrok_token", return_value="tok"), \
                patch.object(connection_settings, "load_ngrok_domain", return_value=None), \
                patch.object(tunnels, "_approval", None), \
                patch.object(ngrok_manager, "start_tunnel", return_value="https://x.ngrok.app") as start:
            res = await ngrok_routes.start_ngrok(
                    schemas.NgrokStartRequest(), req, pb_session=self.tokens["admin"], permit=auth.SessionPermit(self.tokens["admin"]))
        self.assertTrue(res["traffic_policy"])
        start.assert_called_once_with(8000, "tok", None, parse_policy(VALID))


class SettingsCliTests(unittest.TestCase):
    def test_clear_ngrok_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.yml"
            path.write_text(VALID, encoding="utf-8")
            with patch.object(settings_cli, "NGROK_TRAFFIC_POLICY_FILE", path), \
                    patch.object(settings_cli, "_settings", return_value=None):
                self.assertEqual(settings_cli.main(["clear-ngrok-policy"]), 0)
                self.assertFalse(path.exists())
                self.assertEqual(settings_cli.main(["clear-ngrok-policy"]), 0)


if __name__ == "__main__":
    unittest.main()
