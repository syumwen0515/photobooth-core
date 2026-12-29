import io
import tempfile
import time
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from app import app_state, config, main, middleware, pickup_codes, rate_limits, scan_guard


class NormalizePickupCodeTests(unittest.TestCase):
    def test_accepts_standard_and_tolerant_input(self):
        self.assertEqual(pickup_codes.normalize_pickup_code("ABCDEF"), "ABCDEF")
        self.assertEqual(pickup_codes.normalize_pickup_code(" abc def "), "ABCDEF")
        self.assertEqual(pickup_codes.normalize_pickup_code("abc-def"), "ABCDEF")
        self.assertEqual(pickup_codes.normalize_pickup_code("ＡＢＣ２３４"), "ABC234")   # 全形
        self.assertEqual(pickup_codes.normalize_pickup_code("abcd2345"), "ABCD2345")     # 8 碼

    def test_rejects_everything_outside_allowlist(self):
        for value in (
            "", "ABCDE", "ABCDEFG", "ABCDEFGHJ", "ABCDE0", "ABCDEO", "ABCDE1", "ABCDEI",
            "' OR 1=1--", "<script>", "ABC/EF", "../../x", "ABC%20F", "ABCDE\x00",
            "ABCDEſ",            # Unicode 大小寫轉換後會變成 S，必須擋下
            "ABCDEＩ",           # 全形 I 轉半形後是易混淆字元
            "A" * 33, None, 123, ["ABCDEF"],
        ):
            self.assertIsNone(pickup_codes.normalize_pickup_code(value), repr(value))

    def test_line_lookup_takes_normalized_codes_only(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(config, "INCOMING_DIR", Path(folder)), patch.dict(
            pickup_codes.code_to_file, {"ABCDEF": "photo.jpg"}, clear=True
        ):
            (Path(folder) / "photo.jpg").write_bytes(b"x")  # 照片不在時，LINE 和網頁一樣回覆找不到
            self.assertEqual(pickup_codes.lookup_code("ABCDEF"), "photo.jpg")
            self.assertIsNone(pickup_codes.lookup_code("abc def"))


class WebPickupTests(unittest.TestCase):
    CODE = "ABCDEF"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.incoming = root / "incoming"
        self.thumbs = root / "thumbs"
        self.incoming.mkdir()
        self.thumbs.mkdir()
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "white").save(buf, "JPEG")
        (self.incoming / "photo.jpg").write_bytes(buf.getvalue())
        self.clock = 1000.0
        self.patches = [
            patch.dict(app_state.runtime_settings._values, {
                "pickup_fail_limit": 3,
                "pickup_fail_window_seconds": 600,
                "pickup_block_duration_seconds": 900,
            }),
            patch.object(config, "INCOMING_DIR", self.incoming),
            patch.object(config, "THUMB_DIR", self.thumbs),
            patch.object(config, "TRUSTED_PROXY_IPS", set()),
            patch.object(rate_limits, "code_request_log", defaultdict(list)),
            patch.object(pickup_codes, "_pickup_fail_log", {}),
            patch.object(pickup_codes, "_pickup_blocked_until", {}),
            patch.dict(pickup_codes.code_to_file, {self.CODE: "photo.jpg"}, clear=True),
            *(patch.object(module, "time", SimpleNamespace(monotonic=lambda: self.clock, time=time.time))
              for module in (middleware, pickup_codes, rate_limits)),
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
        self.temp_dir.cleanup()

    def lookup(self, code, **kwargs):
        return self.client.post("/api/pickup", json={"code": code}, **kwargs)

    def test_pickup_page_is_served_with_nonce_and_noindex(self):
        response = self.client.get("/pickup")
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="robots" content="noindex', response.text)
        self.assertNotIn("__CSP_NONCE__", response.text)
        self.assertIn("noindex", response.headers.get("x-robots-tag", ""))

    def test_valid_code_returns_download_url(self):
        response = self.lookup(" abc-def ")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"download_url": "/download/ABCDEF"})
        self.assertEqual(self.client.get("/download/ABCDEF").status_code, 200)

    def test_wrong_format_and_unknown_code_look_identical(self):
        bad_format = self.lookup("<script>")
        unknown = self.lookup("ZZZZZZ")
        self.assertEqual(bad_format.status_code, 404)
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(bad_format.json(), unknown.json())
        self.assertNotIn("script", bad_format.text)

    def test_missing_photo_file_looks_like_unknown_code(self):
        (self.incoming / "photo.jpg").unlink()
        self.assertEqual(self.lookup(self.CODE).json(), self.lookup("ZZZZZZ").json())

    def test_injection_payloads_are_rejected_without_echo(self):
        app_state.runtime_settings._values["pickup_fail_limit"] = 100
        for payload in ("' OR '1'='1", "../../etc/passwd", "ABC%2FEF", "${7*7}", "\"><img src=x>"):
            response = self.lookup(payload)
            self.assertEqual(response.status_code, 404, payload)
            self.assertNotIn(payload, response.text)

    def test_body_must_be_json_string_of_limited_length(self):
        self.assertEqual(self.client.post("/api/pickup", data={"code": self.CODE}).status_code, 415)
        self.assertEqual(self.client.post(
            "/api/pickup", content='{"code": "ABCDEF"}', headers={"Content-Type": "text/plain"},
        ).status_code, 415)
        self.assertEqual(self.client.post(
            "/api/pickup", content="not json", headers={"Content-Type": "application/json"},
        ).status_code, 400)
        self.assertEqual(self.client.post("/api/pickup", json=["ABCDEF"]).status_code, 400)
        # 型別錯誤、過長與查無照片同樣回 404，不另外透露原因
        self.assertEqual(self.client.post("/api/pickup", json={"code": 123456}).status_code, 404)
        self.assertEqual(self.client.post("/api/pickup", json={"code": "A" * 200}).status_code, 404)

    def test_cross_site_origin_is_rejected(self):
        response = self.lookup(self.CODE, headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)

    def test_too_many_wrong_codes_pause_all_pickup_lookups(self):
        for _ in range(2):
            self.assertEqual(self.lookup("ZZZZZZ").status_code, 404)
        with self.assertLogs("app", level="WARNING") as logs:
            self.assertEqual(self.lookup("YYYYYY").status_code, 404)
        self.assertNotIn("testclient", logs.output[0])

        blocked = self.lookup(self.CODE)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.headers["retry-after"], "900")
        # 取件連結、原圖、縮圖也一起暫停，不能換入口繼續猜
        self.assertEqual(self.client.get("/download/ABCDEF").status_code, 429)
        self.assertEqual(self.client.get("/api/photo/ABCDEF").status_code, 429)
        self.assertEqual(self.client.get("/api/photo/ABCDEF/thumb").status_code, 429)
        # 其他頁面不受影響
        self.assertEqual(self.client.get("/").status_code, 200)

        self.clock += 900
        self.assertEqual(self.lookup(self.CODE).status_code, 200)

    def test_guesses_through_download_links_count_too(self):
        for code in ("ZZZZZZ", "YYYYYY", "XXXXXX"):
            response = self.client.get(f"/api/photo/{code}")
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get("/download/ABCDEF").status_code, 429)

    def test_successful_lookups_do_not_count_or_reset_failures(self):
        self.lookup("ZZZZZZ")
        self.lookup("YYYYYY")
        for _ in range(5):
            self.assertEqual(self.lookup(self.CODE).status_code, 200)
            self.assertEqual(self.client.get("/api/photo/ABCDEF").status_code, 200)
        # 正確取件碼不會清掉錯誤紀錄，第 3 次錯誤仍觸發暫停
        self.lookup("XXXXXX")
        self.assertEqual(self.lookup(self.CODE).status_code, 429)

    def test_failures_expire_after_window(self):
        self.lookup("ZZZZZZ")
        self.lookup("YYYYYY")
        self.clock += 601
        self.lookup("XXXXXX")
        self.assertEqual(self.lookup(self.CODE).status_code, 200)

    def test_download_page_404_has_link_back_to_pickup_page(self):
        response = self.client.get("/download/ZZZZZZ")
        self.assertEqual(response.status_code, 404)
        self.assertIn('id="pk-form"', response.text)
        self.assertIn('data-notice="not-found"', response.text)
        self.assertIn("可能是輸入錯誤、已過期或已停用", response.text)  # 只列出可能，不說是哪一種
        self.assertNotIn("ZZZZZZ", response.text)
        self.assertIn("noindex", response.text)

    def test_wrong_codes_and_busy_are_reported_differently(self):
        with patch.object(rate_limits, "check_code_rate_limit", return_value=False):
            busy = self.lookup(self.CODE)
            page = self.client.get(f"/download/{self.CODE}")
        self.assertEqual((busy.status_code, busy.headers["x-limit-reason"]), (429, "busy"))
        self.assertEqual(page.status_code, 429)
        self.assertIn('data-notice="busy"', page.text)
        for code in ("ZZZZZZ", "YYYYYY", "XXXXXX"):
            self.lookup(code)
        blocked = self.lookup(self.CODE)
        page = self.client.get(f"/download/{self.CODE}")
        self.assertEqual((blocked.status_code, blocked.headers["x-limit-reason"]), (429, "wrong-codes"))
        self.assertIn('data-notice="wrong-codes"', page.text)
        self.assertIn(f'data-retry-after="{blocked.headers["retry-after"]}"', page.text)

    def test_download_page_only_embeds_normalized_code(self):
        response = self.client.get("/download/abc-def")
        self.assertEqual(response.status_code, 200)
        self.assertIn("ABCDEF", response.text)
        self.assertNotIn("abc-def", response.text)

    def test_cleanup_removes_expired_records(self):
        pickup_codes._pickup_fail_log["1.2.3.4"] = [self.clock - 601]
        pickup_codes._pickup_blocked_until["5.6.7.8"] = self.clock - 1
        pickup_codes.cleanup_pickup_records(self.clock)
        self.assertEqual(pickup_codes._pickup_fail_log, {})
        self.assertEqual(pickup_codes._pickup_blocked_until, {})


if __name__ == "__main__":
    unittest.main()
