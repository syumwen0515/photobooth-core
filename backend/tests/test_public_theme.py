"""前台深淺色模式：共用片段插入自拍／取件／照片頁，且通過 CSP nonce。"""
import re
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main, pickup_codes, scan_guard
from app.config import PUBLIC_THEME_PLACEHOLDER


class PublicThemeTests(unittest.TestCase):
    CODE = "ABCDEF"

    def setUp(self):
        self.patches = [
            patch.dict(pickup_codes.code_to_file, {self.CODE: "photo.jpg"}, clear=True),
            patch.object(pickup_codes, "resolve_pickup_code", lambda request, code: (self.CODE, "photo.jpg")),
        ]
        for item in self.patches:
            item.start()
        scan_guard._scan_request_log.clear()
        scan_guard._scan_blocked_until.clear()
        self.client = TestClient(main.app)

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()

    def assert_theme_injected(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        html = response.text
        nonce = re.search(r"'nonce-([^']+)'", response.headers["content-security-policy"]).group(1)
        self.assertNotIn(PUBLIC_THEME_PLACEHOLDER, html)
        self.assertNotIn("__CSP_NONCE__", html)
        self.assertEqual(html.count("pb-public-theme"), 1, path)
        self.assertIn('[data-theme="dark"]', html)
        self.assertIn('name="color-scheme" content="light dark"', html)
        # 片段在頁面樣式之前（頁面樣式才能使用 token），且每個 inline script/style 都帶本次 nonce
        self.assertLess(html.index("--pb-bg"), html.index("var(--pb-bg)"))
        for tag in re.findall(r"<(?:script|style)(?![^>]*\bsrc=)[^>]*>", html):
            self.assertIn(f'nonce="{nonce}"', tag, f"{path}: {tag}")
        # CSP 封鎖 inline attribute
        markup = re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.S)
        self.assertNotRegex(markup, r"\s(?:on[a-z]+|style)=\"")

    def test_selfie_page(self):
        self.assert_theme_injected("/app")

    def test_pickup_page(self):
        self.assert_theme_injected("/pickup")

    def test_download_page(self):
        self.assert_theme_injected(f"/download/{self.CODE}")

    def test_index_stays_dark_only(self):
        # 首頁本來就是深色設計（底圖 + 深色遮罩 + 雪花），不插入切換片段
        html = self.client.get("/").text
        self.assertNotIn("pb-public-theme", html)
        self.assertNotIn(PUBLIC_THEME_PLACEHOLDER, html)


if __name__ == "__main__":
    unittest.main()
