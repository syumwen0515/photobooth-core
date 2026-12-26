import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import app_state, auth, config, main
from app.config import LOG_FORMAT, LOG_REDACT_CODE_PATH_PREFIXES
from app.log_store import LogStore, Redactor, mask_ips


def make_store(directory, secrets=(), max_bytes=64 * 1024, backup_count=2):
    redactor = Redactor(LOG_REDACT_CODE_PATH_PREFIXES, lambda: list(secrets))
    return LogStore(Path(directory), "test.log", max_bytes, backup_count, LOG_FORMAT, redactor)


class LogStoreUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.logger = logging.getLogger(f"test_system_logs.{id(self)}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.store = make_store(self.temp_dir.name, secrets=["LineSecretValue987"])
        self.assertTrue(self.store.install([self.logger]))

    def tearDown(self):
        self.store.uninstall()
        self.temp_dir.cleanup()

    def test_secrets_are_redacted_on_disk(self):
        self.logger.info("token=abcdef123456 password: hunter22 Authorization: Bearer eyJhbGciOiJIUzI1NiJ9")
        self.logger.info("saved LineSecretValue987 GET /download/AB12CD /api/photo/XY98ZW/thumb")
        content = self.store.path.read_text(encoding="utf-8")
        for secret in ("abcdef123456", "hunter22", "eyJhbGciOiJIUzI1NiJ9", "LineSecretValue987", "AB12CD", "XY98ZW"):
            self.assertNotIn(secret, content)
        self.assertIn("/download/***", content)
        self.assertIn("/api/photo/***/thumb", content)

    def test_secret_added_later_is_redacted_on_read(self):
        secrets = []
        store = LogStore(Path(self.temp_dir.name), "late.log", 64 * 1024, 1, LOG_FORMAT,
                         Redactor((), lambda: list(secrets)))
        other = logging.getLogger(f"test_system_logs.late.{id(self)}")
        other.propagate = False
        other.setLevel(logging.INFO)
        store.install([other])
        try:
            other.info("value NewlySavedToken42")
            secrets.append("NewlySavedToken42")
            store.redactor.invalidate_secrets()
            text = store.export()
            self.assertNotIn("NewlySavedToken42", text)
        finally:
            store.uninstall()

    def test_multiline_messages_cannot_forge_records(self):
        self.logger.error("first\n[2020-01-01 00:00:00,000] ERROR: forged")
        try:
            raise ValueError("boom")
        except ValueError:
            self.logger.exception("failed")
        entries = self.store.read()["entries"]
        self.assertEqual(len(entries), 2)
        self.assertIn("forged", entries[0]["text"])
        self.assertIn("ValueError: boom", entries[1]["text"])

    def test_filters_and_ip_masking(self):
        self.logger.debug("debug from 203.0.113.45")
        self.logger.warning("warn from 2001:db8:1234::1 at 12:30:45")
        self.logger.error("error from 10.1.2.3")
        warn = self.store.read(min_level="WARNING")["entries"]
        self.assertEqual([e["level"] for e in warn], ["WARNING", "ERROR"])
        self.assertIn("2001:db8:x:x::", warn[0]["text"])
        self.assertIn("12:30:45", warn[0]["text"])
        self.assertIn("10.1.x.x", warn[1]["text"])
        shown = self.store.read(query="203.0", hide_ips=False)["entries"]
        self.assertEqual(len(shown), 1)
        self.assertIn("203.0.113.45", shown[0]["text"])
        self.assertEqual(self.store.read(query="113.45")["entries"], [])  # 遮蔽後不能用 IP 搜尋到
        self.assertEqual(mask_ips("v999.1.1.1 and 1.2.3.4"), "v999.1.1.1 and 1.2.x.x")

    def test_pagination_cursor_does_not_repeat_or_skip(self):
        for i in range(25):
            self.logger.info("line %02d", i)
        seen = []
        page = self.store.read(limit=7)
        seen = [e["text"] for e in page["entries"]] + seen
        while page["has_more"]:
            # 翻頁期間持續寫入新紀錄，不應影響更早的頁面
            self.logger.info("new while paging")
            page = self.store.read(limit=7, **page["cursor"])
            seen = [e["text"] for e in page["entries"]] + seen
        lines = [text.split(": ", 1)[1] for text in seen]
        self.assertEqual(lines, [f"line {i:02d}" for i in range(25)])

    def test_pagination_with_identical_timestamps(self):
        self.store.uninstall()
        head = "[2026-12-08 10:00:00,000] INFO: "
        self.store.path.write_text("".join(f"{head}same {i:02d}\n" for i in range(10)), encoding="utf-8")
        seen = []
        page = self.store.read(limit=3)
        seen = [e["text"] for e in page["entries"]] + seen
        while page["has_more"]:
            with self.store.path.open("a", encoding="utf-8") as f:
                f.write(f"{head}appended\n")
            page = self.store.read(limit=3, **page["cursor"])
            seen = [e["text"] for e in page["entries"]] + seen
        self.assertEqual([t.split(": ", 1)[1] for t in seen], [f"same {i:02d}" for i in range(10)])

    def test_rotation_reads_all_files_in_order(self):
        store = make_store(self.temp_dir.name, max_bytes=64 * 1024, backup_count=3)
        store.path = store.path.with_name("rot.log")
        other = logging.getLogger(f"test_system_logs.rot.{id(self)}")
        other.propagate = False
        other.setLevel(logging.INFO)
        store.install([other])
        try:
            for i in range(1500):
                other.info("rotating record %04d %s", i, "x" * 60)
            self.assertGreater(len(store.files()), 1)
            texts = store.export().splitlines()
            numbers = [int(t.split("record ")[1][:4]) for t in texts]
            self.assertEqual(numbers, sorted(numbers))
            self.assertEqual(numbers[-1], 1499)
        finally:
            store.uninstall()

    def test_log_viewer_access_lines_are_skipped(self):
        store = LogStore(Path(self.temp_dir.name), "access.log", 64 * 1024, 1, LOG_FORMAT, Redactor(()),
                         skip_access_paths=("/api/admin/logs",))
        access = logging.getLogger("uvicorn.access")
        old_level = access.level
        access.setLevel(logging.INFO)
        store.install([access])
        try:
            fmt = '%s - "%s %s HTTP/%s" %d'
            access.info(fmt, "127.0.0.1:1", "GET", "/api/admin/logs?level=INFO", "1.1", 200)
            access.info(fmt, "127.0.0.1:1", "GET", "/api/admin/logs/download", "1.1", 200)
            texts = store.export()
            self.assertNotIn("/api/admin/logs?", texts)
            self.assertIn("/api/admin/logs/download", texts)
        finally:
            store.uninstall()
            access.setLevel(old_level)

    def test_install_failure_is_reported(self):
        blocker = Path(self.temp_dir.name) / "not-a-dir"
        blocker.write_text("x")
        store = make_store(blocker / "logs")
        self.assertFalse(store.install([logging.getLogger("unused")]))
        self.assertFalse(store.enabled)
        self.assertIn("無法寫入日誌目錄", store.error)
        self.assertEqual(store.read()["entries"], [])


class SystemLogsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.logger = logging.getLogger(f"test_system_logs.api.{id(self)}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.store = make_store(self.temp_dir.name)
        self.store.install([self.logger])
        self.patch = patch.object(app_state, "log_store", self.store)
        self.patch.start()
        self.client = TestClient(main.app)
        self.tokens = []

    def tearDown(self):
        for token in self.tokens:
            auth.destroy_session(token)
        self.patch.stop()
        self.store.uninstall()
        self.temp_dir.cleanup()

    def login(self, username="admin"):
        token = auth.create_session(username)
        self.tokens.append(token)
        self.client.cookies.set(config.SESSION_COOKIE_NAME, token)

    def test_requires_super_admin(self):
        self.assertEqual(self.client.get(config.API_ADMIN_LOGS_ROUTE).status_code, 401)
        self.assertEqual(self.client.get(config.API_ADMIN_LOGS_DOWNLOAD_ROUTE).status_code, 401)
        self.login("staff")
        self.assertEqual(self.client.get(config.API_ADMIN_LOGS_ROUTE).status_code, 403)
        self.assertEqual(self.client.get(config.API_ADMIN_LOGS_DOWNLOAD_ROUTE).status_code, 403)

    def test_view_and_download(self):
        self.logger.info("visitor 198.51.100.20 opened /download/QW12ER")
        self.logger.error("something failed")
        self.login()
        response = self.client.get(config.API_ADMIN_LOGS_ROUTE)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["enabled"])
        self.assertEqual(len(data["entries"]), 2)
        self.assertIn("198.51.x.x", data["entries"][0]["text"])
        self.assertNotIn("QW12ER", data["entries"][0]["text"])

        data = self.client.get(config.API_ADMIN_LOGS_ROUTE, params={"level": "error"}).json()
        self.assertEqual([e["level"] for e in data["entries"]], ["ERROR"])
        self.assertEqual(self.client.get(config.API_ADMIN_LOGS_ROUTE, params={"level": "TRACE"}).status_code, 400)
        self.assertEqual(self.client.get(config.API_ADMIN_LOGS_ROUTE, params={"q": "x" * 101}).status_code, 400)

        with self.assertLogs("app", level="WARNING") as captured:
            response = self.client.get(config.API_ADMIN_LOGS_DOWNLOAD_ROUTE, params={"hide_ips": "false"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment;", response.headers["content-disposition"])
        self.assertTrue(response.headers["content-type"].startswith("text/plain"))
        self.assertIn("198.51.100.20", response.text)
        self.assertNotIn("QW12ER", response.text)
        self.assertTrue(any("系統日誌已由 admin 下載" in line for line in captured.output))


if __name__ == "__main__":
    unittest.main()
