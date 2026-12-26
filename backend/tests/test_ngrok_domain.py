import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, connection_settings
from types import SimpleNamespace

from app.ngrok_manager import domain_option_candidates, normalize_domain


class NgrokDomainTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_domain(" https://Photo.Example.com/ "), "photo.example.com")
        self.assertIsNone(normalize_domain("  "))
        for bad in ("localhost", "a b.com", "foo.com:8080", "-x.example.com"):
            with self.assertRaises(ValueError):
                normalize_domain(bad)

    def test_endpoints_api_uses_url_first(self):
        # pyngrok >= 8 走 /api/endpoints：先送 domain 會讓 agent 記警告
        first = domain_option_candidates("photo.example.com", SimpleNamespace(config_version="3"))[0]
        self.assertEqual(first, {"url": "https://photo.example.com"})

    def test_tunnels_api_uses_domain_first(self):
        for cfg in (SimpleNamespace(config_version="2"), SimpleNamespace()):
            first = domain_option_candidates("photo.example.com", cfg)[0]
            self.assertEqual(first, {"domain": "photo.example.com"})

    def test_installed_pyngrok_default_first_choice_not_rejected(self):
        from pyngrok import conf
        opts = domain_option_candidates("photo.example.com", conf.get_default())[0]
        if str(getattr(conf.get_default(), "config_version", "2")) == "3":
            self.assertIn("url", opts)

    def test_start_tunnel_sends_url_once_on_endpoints_api(self):
        from pyngrok import conf, ngrok
        from app import ngrok_manager

        calls = []

        def fake_connect(port, proto, **opts):
            calls.append(opts)
            return SimpleNamespace(public_url="https://photo.example.com")

        with patch.object(conf.get_default(), "config_version", "3"), \
                patch.object(ngrok, "connect", side_effect=fake_connect), \
                patch.object(ngrok_manager, "_tunnel", None):
            url = ngrok_manager.start_tunnel(8000, domain="photo.example.com")
        self.assertEqual(url, "https://photo.example.com")
        self.assertEqual(calls, [{"url": "https://photo.example.com"}])

    def test_domain_and_token_coexist(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "ngrok_config.json"
            with patch.object(config, "NGROK_CONFIG_FILE", cfg), patch.dict("os.environ", {}, clear=False):
                os.environ.pop("NGROK_DOMAIN", None)
                connection_settings.save_ngrok_domain("photo.example.com")
                connection_settings.save_ngrok_token("tok")
                self.assertEqual(json.loads(cfg.read_text())["domain"], "photo.example.com")
                self.assertEqual(connection_settings.load_ngrok_domain(), "photo.example.com")
                connection_settings.save_ngrok_domain(None)
                self.assertIsNone(connection_settings.load_ngrok_domain())
                self.assertEqual(connection_settings.load_ngrok_token(), "tok")


if __name__ == "__main__":
    unittest.main()
