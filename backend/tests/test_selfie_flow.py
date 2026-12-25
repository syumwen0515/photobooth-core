import io
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
except ImportError:  # httpx 為測試專用依賴
    TestClient = None
from PIL import Image, ImageDraw

from app import app_state, auth, config, main, pickup_codes, rate_limits, site_settings, template_store


def _template_png() -> bytes:
    img = Image.new("RGBA", (300, 400), (10, 20, 30, 255))
    ImageDraw.Draw(img).rectangle([20, 30, 219, 229], fill=(0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (640, 480), (200, 30, 30)).save(buf, format="JPEG")
    return buf.getvalue()


@unittest.skipIf(TestClient is None, "需要 httpx 才能使用 TestClient")
class SelfieFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for d in ("templates", "incoming"):
            (root / d).mkdir()
        self.patches = [
            patch.object(config, "TEMPLATES_DIR", root / "templates"),
            patch.object(config, "TEMPLATES_META_FILE", root / "templates.json"),
            patch.object(config, "SELFIE_CONFIG_FILE", root / "selfie.json"),
            patch.object(config, "INCOMING_DIR", root / "incoming"),
            patch.object(config, "PHOTO_CODES_FILE", root / "codes.json"),
            patch.object(template_store, "templates_cache", None),
            patch.object(site_settings, "selfie_config_cache", None),
            patch.object(auth, "validate_session", return_value="admin"),
        ]
        for p in self.patches:
            p.start()
        rate_limits.selfie_request_log.clear()
        rate_limits.code_request_log.clear()
        self.client = TestClient(main.app)
        csrf = self.client.get("/api/auth/csrf").json()["token"]
        self.client.headers["X-CSRF-Token"] = csrf

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _upload_template(self):
        res = self.client.post(
            f"{config.API_ADMIN_PREFIX}/templates",
            files={"file": ("tpl.png", _template_png(), "image/png")},
            data={"name": "demo"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def test_login_page_redirects_only_for_valid_session(self):
        with patch.object(
            auth,
            "validate_session",
            side_effect=lambda token, touch=True: "admin" if token == "valid-session" else None,
        ):
            anonymous = self.client.get("/login")
            invalid = self.client.get("/login", cookies={config.SESSION_COOKIE_NAME: "expired-session"})
            authenticated = self.client.get(
                "/login",
                cookies={config.SESSION_COOKIE_NAME: "valid-session"},
                follow_redirects=False,
            )

        self.assertEqual(anonymous.status_code, 200)
        self.assertIn('id="loginForm"', anonymous.text)
        self.assertEqual(invalid.status_code, 200)
        self.assertIn('id="loginForm"', invalid.text)
        self.assertEqual(authenticated.status_code, 302)
        self.assertEqual(authenticated.headers["location"], "/admin")

    def test_upload_detects_slot_and_rejects_bad_slot_update(self):
        tpl = self._upload_template()
        self.assertEqual(tpl["slots"], [{"slot_id": 1, "x": 20, "y": 30, "width": 200, "height": 200}])
        bad = self.client.post(
            f"{config.API_ADMIN_PREFIX}/templates/{tpl['id']}/slots",
            json={"slots": [{"slot_id": 1, "x": 250, "y": 0, "width": 100, "height": 100}]},
        )
        self.assertEqual(bad.status_code, 400)

    def test_template_id_path_traversal_rejected(self):
        res = self.client.get(f"{config.API_ADMIN_PREFIX}/templates/..%2F..%2Fetc/image")
        self.assertEqual(res.status_code, 404)

    def test_admin_photo_upload_rejects_file_over_limit(self):
        with patch.object(config, "MAX_FILE_SIZE_BYTES", 3):
            res = self.client.post(
                f"{config.API_ADMIN_PREFIX}/upload-incoming",
                files={"file": ("photo.jpg", b"four", "image/jpeg")},
            )

        self.assertEqual(res.status_code, 413)

    def test_corrupt_pickup_code_file_fails_closed(self):
        codes_path = config.PHOTO_CODES_FILE
        codes_path.write_text("{invalid", encoding="utf-8")

        with self.assertRaisesRegex(RuntimeError, "取件碼資料無法讀取"):
            pickup_codes.load_photo_codes()

        self.assertEqual(codes_path.read_text(encoding="utf-8"), "{invalid")

    def test_code_assignment_rolls_back_when_persistence_fails(self):
        with patch.dict(pickup_codes.code_by_file, {}, clear=True), patch.dict(
            pickup_codes.code_to_file, {}, clear=True
        ), patch.object(pickup_codes, "save_photo_codes", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                pickup_codes.assign_code("photo.jpg")

            self.assertNotIn("photo.jpg", pickup_codes.code_by_file)
            self.assertFalse(pickup_codes.code_to_file)

    def test_customer_composite_requires_enabled_switch(self):
        tpl = self._upload_template()
        res = self.client.post(
            f"{config.API_CUSTOMER_PREFIX}/composite",
            data={"template_id": tpl["id"]},
            files=[("files", ("a.jpg", _jpeg(), "image/jpeg"))],
        )
        self.assertEqual(res.status_code, 403)

    def test_customer_composite_creates_pickup_code_and_rate_limits(self):
        tpl = self._upload_template()
        self.client.post(f"{config.API_ADMIN_PREFIX}/selfie-settings", json={"enabled": True})

        def submit():
            return self.client.post(
                f"{config.API_CUSTOMER_PREFIX}/composite",
                data={"template_id": tpl["id"]},
                files=[("files", ("a.jpg", _jpeg(), "image/jpeg"))],
            )

        res = submit()
        self.assertEqual(res.status_code, 200, res.text)
        code = res.json()["code"]
        self.assertEqual(res.json()["download_url"], f"/download/{code}")
        self.assertEqual(len(list(config.INCOMING_DIR.glob("*_selfie*.jpg"))), 1)
        self.assertIsNotNone(pickup_codes.lookup_code(code))

        wrong_count = self.client.post(
            f"{config.API_CUSTOMER_PREFIX}/composite",
            data={"template_id": tpl["id"]},
            files=[("files", ("a.jpg", _jpeg(), "image/jpeg")), ("files", ("b.jpg", _jpeg(), "image/jpeg"))],
        )
        self.assertEqual(wrong_count.status_code, 409)
        garbage = self.client.post(
            f"{config.API_CUSTOMER_PREFIX}/composite",
            data={"template_id": tpl["id"]},
            files=[("files", ("a.jpg", b"not an image", "image/jpeg"))],
        )
        self.assertEqual(garbage.status_code, 400)

        with patch.dict(app_state.runtime_settings._values, {"selfie_rate_limit": 1}):
            self.assertEqual(submit().status_code, 429)

    def _raw_composite(self, client_ip="198.51.100.7"):
        """直接呼叫 ASGI app，記錄路由是否讀取了上傳內容（TestClient 會先把 body 全部送完）。"""
        import asyncio

        state = {"body_read": False}
        messages = []
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": f"{config.API_CUSTOMER_PREFIX}/composite",
            "raw_path": f"{config.API_CUSTOMER_PREFIX}/composite".encode(), "root_path": "",
            "query_string": b"", "client": (client_ip, 50000), "server": ("testserver", 80),
            "headers": [(b"host", b"testserver"), (b"content-type", b"multipart/form-data; boundary=x"),
                        (b"content-length", b"1000")],
        }

        async def receive():
            state["body_read"] = True
            return {"type": "http.request", "body": b"x" * 1000, "more_body": False}

        async def send(message):
            messages.append(message)

        asyncio.run(main.app(scope, receive, send))
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        return status, state["body_read"]

    def test_disabled_selfie_is_rejected_before_reading_upload(self):
        status, body_read = self._raw_composite()
        self.assertEqual(status, 403)
        self.assertFalse(body_read)

    def test_rate_limited_selfie_is_rejected_before_reading_upload(self):
        self.client.post(f"{config.API_ADMIN_PREFIX}/selfie-settings", json={"enabled": True})
        with patch.dict(app_state.runtime_settings._values, {"selfie_rate_limit": 1}):
            rate_limits.selfie_request_log["198.51.100.8"] = [__import__("time").monotonic()]
            status, body_read = self._raw_composite("198.51.100.8")
        self.assertEqual(status, 429)
        self.assertFalse(body_read)

    def test_low_disk_space_stops_selfie_before_reading_upload(self):
        self.client.post(f"{config.API_ADMIN_PREFIX}/selfie-settings", json={"enabled": True})
        with patch.object(shutil, "disk_usage", return_value=shutil._ntuple_diskusage(1, 1, 0)):
            status, body_read = self._raw_composite()
        self.assertEqual(status, 503)
        self.assertFalse(body_read)

    def test_request_pixel_total_is_limited(self):
        tpl = self._upload_template()
        self.client.post(f"{config.API_ADMIN_PREFIX}/selfie-settings", json={"enabled": True})
        with patch.object(config, "COMPOSITE_MAX_REQUEST_PIXELS", 1000):
            res = self.client.post(
                f"{config.API_CUSTOMER_PREFIX}/composite",
                data={"template_id": tpl["id"]},
                files=[("files", ("a.jpg", _jpeg(), "image/jpeg"))],
            )
        self.assertEqual(res.status_code, 400)

    def test_selfie_page_allows_camera_only_on_app_route(self):
        app_res = self.client.get(config.SELFIE_PAGE_ROUTE)
        self.assertIn("camera=(self)", app_res.headers["Permissions-Policy"])
        csp = app_res.headers["Content-Security-Policy"]
        self.assertNotIn("unsafe-inline", csp)
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        self.assertIn(f'<script nonce="{nonce}">', app_res.text)
        self.assertIn("QR Code Generator for JavaScript", app_res.text)
        self.assertNotIn("__QR_CODE_GENERATOR__", app_res.text)
        self.assertNotIn("__CSP_NONCE__", app_res.text)
        other = self.client.get("/login")
        self.assertIn("camera=()", other.headers["Permissions-Policy"])

    def test_mirrored_template_needs_one_photo_per_row(self):
        img = Image.new("RGBA", (300, 400), (10, 20, 30, 255))
        draw = ImageDraw.Draw(img)
        for y in (20, 120, 220):
            for x in (10, 160):
                draw.rectangle([x, y, x + 119, y + 79], fill=(0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        res = self.client.post(
            f"{config.API_ADMIN_PREFIX}/templates",
            files={"file": ("tpl.png", buf.getvalue(), "image/png")},
        )
        tpl = res.json()
        self.assertEqual(len(tpl["slots"]), 6)
        self.assertTrue(tpl["mirror_rows"])
        self.client.post(f"{config.API_ADMIN_PREFIX}/selfie-settings", json={"enabled": True})
        listed = self.client.get(f"{config.API_CUSTOMER_PREFIX}/templates").json()["templates"]
        self.assertEqual(len(listed[0]["slots"]), 3)

        def submit(n):
            return self.client.post(
                f"{config.API_CUSTOMER_PREFIX}/composite",
                data={"template_id": tpl["id"]},
                files=[("files", (f"{i}.jpg", _jpeg(), "image/jpeg")) for i in range(n)],
            )

        self.assertEqual(submit(6).status_code, 409)
        self.assertEqual(submit(3).status_code, 200)

    def test_admin_page_does_not_allow_camera(self):
        res = self.client.get("/admin")
        self.assertIn("camera=()", res.headers["Permissions-Policy"])
        csp = res.headers["Content-Security-Policy"]
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("cdn.tailwindcss.com", csp)
        self.assertRegex(csp, r"style-src 'self' 'nonce-[^']+'")
        self.assertNotIn('id="cameraStartBtn"', res.text)

    def test_index_selfie_button_links_to_app(self):
        res = self.client.get("/")
        self.assertIn('href="/app" class="btn-ghost" data-i18n="idx.selfie"', res.text)


def _png(size=(300, 400), holes=()) -> bytes:
    img = Image.new("RGBA", size, (10, 20, 30, 255))
    draw = ImageDraw.Draw(img)
    for x, y, w, h in holes:
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=(0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@unittest.skipIf(TestClient is None, "需要 httpx 才能使用 TestClient")
class TemplateEditorApiTests(unittest.TestCase):
    setUp = SelfieFlowTests.setUp
    tearDown = SelfieFlowTests.tearDown

    def _upload(self, content, name="demo"):
        res = self.client.post(
            f"{config.API_ADMIN_PREFIX}/templates",
            files={"file": ("tpl.png", content, "image/png")},
            data={"name": name},
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _customer_templates(self):
        self.client.post(f"{config.API_ADMIN_PREFIX}/selfie-settings", json={"enabled": True})
        return self.client.get(f"{config.API_CUSTOMER_PREFIX}/templates").json()["templates"]

    def test_rename_keeps_chinese_and_strips_markup(self):
        tpl = self._upload(_png(holes=[(20, 30, 100, 100)]))
        res = self.client.put(f"{config.API_ADMIN_PREFIX}/templates/{tpl['id']}", json={"name": " 婚禮（雙排）<b>& 1 "})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["name"], "婚禮（雙排）b& 1")
        self.assertEqual(res.json()["slots"], tpl["slots"])
        empty = self.client.put(f"{config.API_ADMIN_PREFIX}/templates/{tpl['id']}", json={"name": " <> "})
        self.assertEqual(empty.status_code, 400)

    def test_png_without_transparency_is_accepted_but_hidden_until_framed(self):
        tpl = self._upload(_png())
        self.assertEqual(tpl["slots"], [])
        self.assertEqual(self._customer_templates(), [])
        res = self.client.put(f"{config.API_ADMIN_PREFIX}/templates/{tpl['id']}", json={"slots": [
            {"slot_id": 1, "x": 10, "y": 10, "width": 100, "height": 80, "layer": "over", "photo": 1},
        ]})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(len(self._customer_templates()), 1)
        ok = self.client.post(
            f"{config.API_CUSTOMER_PREFIX}/composite",
            data={"template_id": tpl["id"]},
            files=[("files", ("0.jpg", _jpeg(), "image/jpeg"))],
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        saved = next(iter((Path(self.tmp.name) / "incoming").glob("*.jpg")))
        self.assertGreater(Image.open(saved).convert("RGB").getpixel((50, 50))[0], 150)  # 紅色照片蓋在深色模板上

    def test_photo_order_and_shared_frames_reach_customer(self):
        tpl = self._upload(_png(holes=[(10, 10, 100, 80), (150, 10, 100, 80), (10, 200, 100, 80)]))
        slots = [
            {"slot_id": 1, "x": 10, "y": 10, "width": 100, "height": 80, "photo": 2},
            {"slot_id": 2, "x": 150, "y": 10, "width": 100, "height": 80, "photo": 2},
            {"slot_id": 3, "x": 10, "y": 200, "width": 120, "height": 60, "photo": 1},
        ]
        res = self.client.put(f"{config.API_ADMIN_PREFIX}/templates/{tpl['id']}", json={"slots": slots})
        self.assertEqual(res.json()["photo_count"], 2)
        listed = self._customer_templates()[0]["slots"]
        self.assertEqual([s["slot_id"] for s in listed], [3, 1])
        self.assertEqual(set(listed[0]), {"slot_id", "x", "y", "width", "height"})

    def test_rejects_gapped_photo_numbers_and_empty_frames(self):
        tpl = self._upload(_png(holes=[(10, 10, 100, 80)]))
        url = f"{config.API_ADMIN_PREFIX}/templates/{tpl['id']}"
        gap = self.client.put(url, json={"slots": [
            {"slot_id": 1, "x": 0, "y": 0, "width": 10, "height": 10, "photo": 1},
            {"slot_id": 2, "x": 20, "y": 0, "width": 10, "height": 10, "photo": 3},
        ]})
        self.assertEqual(gap.status_code, 400)
        partial = self.client.put(url, json={"slots": [
            {"slot_id": 1, "x": 0, "y": 0, "width": 10, "height": 10, "photo": 1},
            {"slot_id": 2, "x": 20, "y": 0, "width": 10, "height": 10},
        ]})
        self.assertEqual(partial.status_code, 400)
        self.assertEqual(self.client.put(url, json={"slots": []}).status_code, 400)
        bad_layer = self.client.put(url, json={"slots": [{"slot_id": 1, "x": 0, "y": 0, "width": 10, "height": 10, "layer": "top"}]})
        self.assertEqual(bad_layer.status_code, 422)

    def test_replace_image_scales_frames_and_bumps_version(self):
        tpl = self._upload(_png(size=(300, 400), holes=[(30, 40, 120, 80)]))
        res = self.client.post(
            f"{config.API_ADMIN_PREFIX}/templates/replace-image",
            data={"template_id": tpl["id"]},
            files={"file": ("new.png", _png(size=(600, 800)), "image/png")},
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual((body["width"], body["height"]), (600, 800))
        self.assertEqual(body["slots"][0]["x"], 60)
        self.assertEqual(body["slots"][0]["width"], 240)
        self.assertEqual(body["image_version"], tpl["image_version"] + 1)
        missing = self.client.post(
            f"{config.API_ADMIN_PREFIX}/templates/replace-image",
            data={"template_id": "tpl_000000000000"},
            files={"file": ("new.png", _png(), "image/png")},
        )
        self.assertEqual(missing.status_code, 404)
