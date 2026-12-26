import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import config, main, pickup_codes, scan_guard, web


class IncomingPaginationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.incoming = Path(self.temp_dir.name) / "incoming"
        self.incoming.mkdir()
        codes = {}
        # photo_00 最舊 … photo_29 最新
        for i in range(30):
            path = self.incoming / f"photo_{i:02d}.jpg"
            path.write_bytes(b"x")
            os.utime(path, (1_000_000 + i, 1_000_000 + i))
            codes[path.name] = f"CODE{i:02d}".replace("0", "A").replace("1", "B")
        (self.incoming / "notes.txt").write_text("ignored")
        self.codes = codes
        self.patches = [
            patch.object(config, "INCOMING_DIR", self.incoming),
            patch.object(web, "require_auth", lambda _session: "admin"),
            patch.dict(pickup_codes.code_by_file, codes, clear=True),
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

    def get(self, **params):
        res = self.client.get(f"{config.API_ADMIN_PREFIX}/incoming", params=params)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def test_default_first_page_newest_first(self):
        data = self.get()
        self.assertEqual(data["total"], 30)
        self.assertEqual(data["count"], 30)
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["page_size"], config.INCOMING_PAGE_SIZE_DEFAULT)
        self.assertEqual(data["pages"], 2)
        self.assertEqual(len(data["photos"]), 24)
        self.assertEqual(data["photos"][0]["filename"], "photo_29.jpg")
        self.assertEqual(data["photos"][0]["code"], self.codes["photo_29.jpg"])

    def test_pages_do_not_overlap_and_cover_all(self):
        seen = []
        for page in (1, 2, 3, 4):
            data = self.get(page=page, page_size=8)
            self.assertEqual(data["pages"], 4)
            seen += [p["filename"] for p in data["photos"]]
        self.assertEqual(seen, [f"photo_{i:02d}.jpg" for i in range(29, -1, -1)])

    def test_page_past_end_is_clamped_to_last_page(self):
        data = self.get(page=99, page_size=8)
        self.assertEqual(data["page"], 4)
        self.assertEqual([p["filename"] for p in data["photos"]],
                         ["photo_05.jpg", "photo_04.jpg", "photo_03.jpg", "photo_02.jpg",
                          "photo_01.jpg", "photo_00.jpg"])

    def test_search_by_code_tolerates_case_and_separators(self):
        code = self.codes["photo_07.jpg"]
        data = self.get(q=f" {code[:3].lower()}-{code[3:].lower()} ")
        self.assertEqual([p["filename"] for p in data["photos"]], ["photo_07.jpg"])
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["total"], 30)

    def test_search_by_filename_and_no_match(self):
        data = self.get(q="PHOTO_2")
        self.assertEqual(data["count"], 10)
        empty = self.get(q="zzz")
        self.assertEqual(empty["photos"], [])
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["pages"], 1)
        self.assertEqual(empty["page"], 1)

    def test_empty_folder(self):
        for p in self.incoming.iterdir():
            p.unlink()
        data = self.get()
        self.assertEqual((data["photos"], data["count"], data["total"], data["pages"]), ([], 0, 0, 1))

    def test_rejects_bad_parameters(self):
        url = f"{config.API_ADMIN_PREFIX}/incoming"
        for params in ({"page": 0}, {"page_size": 0}, {"page_size": config.INCOMING_PAGE_SIZE_MAX + 1},
                       {"page": "x"}, {"q": "a" * 65}):
            self.assertEqual(self.client.get(url, params=params).status_code, 422, params)

    def test_requires_login(self):
        self.patches[1].stop()
        try:
            res = self.client.get(f"{config.API_ADMIN_PREFIX}/incoming")
            self.assertEqual(res.status_code, 401)
        finally:
            self.patches[1].start()


if __name__ == "__main__":
    unittest.main()
