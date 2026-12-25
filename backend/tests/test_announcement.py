import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, config, main, site_settings


class AnnouncementTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings_path = Path(self.temp_dir.name) / "announcement_config.json"
        self.path_patch = patch.object(config, "ANNOUNCEMENT_CONFIG_FILE", self.settings_path)
        self.cache_patch = patch.object(site_settings, "announcement_config_cache", None)
        self.path_patch.start()
        self.cache_patch.start()
        self.client = TestClient(main.app)

    def tearDown(self):
        self.cache_patch.stop()
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def test_announcement_settings_are_admin_only_and_limited_to_800_characters(self):
        self.assertEqual(self.client.get("/api/admin/announcement-settings").status_code, 401)

        token = auth.create_session("admin")
        self.client.cookies.set(config.SESSION_COOKIE_NAME, token)
        try:
            csrf = self.client.get("/api/auth/csrf").json()["token"]
            response = self.client.post(
                "/api/admin/announcement-settings",
                headers={"X-CSRF-Token": csrf},
                json={
                    "enabled": True,
                    "content": (
                        "| Name | Value |\n| --- | --- |\n| Photo | Ready |\n\n"
                        "<script>alert(1)</script> [unsafe](javascript:alert(1))"
                        "\n<img src=\"//tracker.example/pixel\" onerror=\"alert(1)\">"
                    ),
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertTrue(self.settings_path.exists())

            public = self.client.get("/api/announcement")
            rendered = public.json()["content_html"]
            self.assertEqual(public.status_code, 200)
            self.assertIn("<table>", rendered)
            self.assertNotIn("<script>", rendered)
            self.assertNotIn('<a href="javascript:', rendered)
            self.assertNotIn("onerror=", rendered)
            self.assertNotIn("//tracker.example", rendered)

            too_long = self.client.post(
                "/api/admin/announcement-settings",
                headers={"X-CSRF-Token": csrf},
                json={"enabled": True, "content": "x" * 801},
            )
            self.assertEqual(too_long.status_code, 422)
        finally:
            auth.destroy_session(token)

    def test_announcement_is_disabled_by_default(self):
        response = self.client.get("/api/announcement")

        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()["enabled"], response.json()["content_html"]), (False, ""))


if __name__ == "__main__":
    unittest.main()
