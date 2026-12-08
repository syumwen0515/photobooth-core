import asyncio
import json
import unittest
from unittest.mock import patch

from app import main


class _RunningTask:
    def done(self):
        return False


class _Observer:
    def __init__(self, alive):
        self.alive = alive

    def is_alive(self):
        return self.alive


class HealthTests(unittest.TestCase):
    def test_live_endpoint_is_independent_of_dependencies(self):
        response = asyncio.run(main.health_live())
        self.assertEqual(response, {"status": "live"})

    def test_readiness_reports_storage_and_background_processes(self):
        with (
            patch.dict(main._runtime_settings._values, {"min_free_storage_bytes": 0}),
            patch.object(main.app.state, "observer", _Observer(True), create=True),
            patch.object(main.app.state, "cleanup_task", _RunningTask(), create=True),
            patch.object(main.app.state, "perf_task", _RunningTask(), create=True),
        ):
            response = asyncio.run(main.health_ready())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["status"], "ready")

    def test_readiness_returns_service_unavailable_when_watcher_stops(self):
        with (
            patch.dict(main._runtime_settings._values, {"min_free_storage_bytes": 0}),
            patch.object(main.app.state, "observer", _Observer(False), create=True),
            patch.object(main.app.state, "cleanup_task", _RunningTask(), create=True),
            patch.object(main.app.state, "perf_task", _RunningTask(), create=True),
        ):
            response = asyncio.run(main.health_ready())

        self.assertEqual(response.status_code, 503)

    def test_readiness_returns_service_unavailable_when_disk_is_low(self):
        with (
            patch.dict(main._runtime_settings._values, {"min_free_storage_bytes": 10**30}),
            patch.object(main.app.state, "observer", _Observer(True), create=True),
            patch.object(main.app.state, "cleanup_task", _RunningTask(), create=True),
            patch.object(main.app.state, "perf_task", _RunningTask(), create=True),
        ):
            response = asyncio.run(main.health_ready())
        self.assertEqual(response.status_code, 503)
        self.assertFalse(json.loads(response.body)["checks"]["storage_space"])

    def test_production_requires_secure_cookie_https_and_single_worker(self):
        with (
            patch.object(main, "PRODUCTION_MODE", True),
            patch.object(main, "PUBLIC_BASE_URL", "https://photo.example"),
            patch.object(main, "SECURE_COOKIES", False),
        ):
            with self.assertRaises(RuntimeError):
                main._validate_production_config()
        with (
            patch.object(main, "PRODUCTION_MODE", True),
            patch.object(main, "PUBLIC_BASE_URL", "https://photo.example"),
            patch.object(main, "SECURE_COOKIES", True),
            patch.dict("os.environ", {"WEB_CONCURRENCY": "2"}),
        ):
            with self.assertRaises(RuntimeError):
                main._validate_production_config()
        with (
            patch.object(main, "PRODUCTION_MODE", True),
            patch.object(main, "PUBLIC_BASE_URL", "https://photo.example"),
            patch.object(main, "SECURE_COOKIES", True),
            patch.dict("os.environ", {"WEB_CONCURRENCY": "1"}),
        ):
            main._validate_production_config()


if __name__ == "__main__":
    unittest.main()
