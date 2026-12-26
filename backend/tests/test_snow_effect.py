import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth, config, main


class SnowEffectSettingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "index_text.json"
        self.path_patch = patch.object(config, "INDEX_TEXT_FILE", self.path)
        self.path_patch.start()
        self.client = TestClient(main.app)

    def tearDown(self):
        self.path_patch.stop()
        self.temp_dir.cleanup()

    def _login(self):
        token = auth.create_session("admin")
        self.client.cookies.set(config.SESSION_COOKIE_NAME, token)
        return token, self.client.get("/api/auth/csrf").json()["token"]

    def _save(self, csrf, **extra):
        body = {"main_title": "A", "subtitle": "B", "middle_text": "C", "font": "Noto Sans JP", **extra}
        return self.client.post("/api/admin/index-text", headers={"X-CSRF-Token": csrf}, json=body)

    def test_default_is_auto(self):
        self.assertEqual(self.client.get("/api/index-text").json()["snow_effect"], "auto")

    def test_admin_can_switch_modes_and_old_clients_keep_value(self):
        token, csrf = self._login()
        try:
            self.assertEqual(self._save(csrf, snow_effect="off").status_code, 200)
            self.assertEqual(self.client.get("/api/index-text").json()["snow_effect"], "off")
            # 沒帶 snow_effect 的舊版請求不會把設定改回預設
            self.assertEqual(self._save(csrf).status_code, 200)
            self.assertEqual(self.client.get("/api/index-text").json()["snow_effect"], "off")
            self.assertEqual(self._save(csrf, snow_effect="blizzard").status_code, 422)
        finally:
            auth.destroy_session(token)

    def test_invalid_stored_value_falls_back_to_auto(self):
        self.path.write_text(json.dumps({"snow_effect": "<script>"}), encoding="utf-8")
        self.assertEqual(self.client.get("/api/index-text").json()["snow_effect"], "auto")

    def test_index_page_snow_canvas_never_captures_pointer(self):
        html = self.client.get("/").text
        self.assertIn('id="snow-canvas"', html)
        self.assertIn("pointer-events: none", html)
        self.assertIn("prefers-reduced-motion", html)

    def test_index_sections_use_dynamic_viewport_height(self):
        # 手機瀏覽器的 100vh 含被網址列／工具列蓋住的部分，積雪會被擋住
        html = self.client.get("/").text
        self.assertGreaterEqual(html.count("height: 100dvh"), 3)


if __name__ == "__main__":
    unittest.main()
