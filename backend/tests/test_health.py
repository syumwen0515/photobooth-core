import asyncio
import json
import unittest
from unittest.mock import patch

from app import app_state, config, lifecycle
from app.routes import system as system_routes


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
        response = asyncio.run(system_routes.health_live())
        self.assertEqual(response, {"status": "live"})

    def test_readiness_reports_storage_and_background_processes(self):
        with (
            patch.dict(app_state.runtime_settings._values, {"min_free_storage_bytes": 0}),
            patch.object(lifecycle, "incoming_observer", _Observer(True)),
            patch.object(lifecycle, "cleanup_task", _RunningTask()),
            patch.object(lifecycle, "perf_task", _RunningTask()),
        ):
            response = asyncio.run(system_routes.health_ready())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["status"], "ready")

    def test_readiness_returns_service_unavailable_when_watcher_stops(self):
        with (
            patch.dict(app_state.runtime_settings._values, {"min_free_storage_bytes": 0}),
            patch.object(lifecycle, "incoming_observer", _Observer(False)),
            patch.object(lifecycle, "cleanup_task", _RunningTask()),
            patch.object(lifecycle, "perf_task", _RunningTask()),
        ):
            response = asyncio.run(system_routes.health_ready())

        self.assertEqual(response.status_code, 503)

    def test_readiness_returns_service_unavailable_when_disk_is_low(self):
        with (
            patch.dict(app_state.runtime_settings._values, {"min_free_storage_bytes": 10**30}),
            patch.object(lifecycle, "incoming_observer", _Observer(True)),
            patch.object(lifecycle, "cleanup_task", _RunningTask()),
            patch.object(lifecycle, "perf_task", _RunningTask()),
        ):
            response = asyncio.run(system_routes.health_ready())
        self.assertEqual(response.status_code, 503)
        self.assertFalse(json.loads(response.body)["checks"]["storage_space"])

    def test_production_requires_secure_cookie_https_and_single_worker(self):
        with (
            patch.object(config, "PRODUCTION_MODE", True),
            patch.object(config, "PUBLIC_BASE_URL", "https://photo.example"),
            patch.object(config, "SECURE_COOKIES", False),
        ):
            with self.assertRaises(RuntimeError):
                lifecycle._validate_production_config()
        with (
            patch.object(config, "PRODUCTION_MODE", True),
            patch.object(config, "PUBLIC_BASE_URL", "https://photo.example"),
            patch.object(config, "SECURE_COOKIES", True),
            patch.dict("os.environ", {"WEB_CONCURRENCY": "2"}),
        ):
            with self.assertRaises(RuntimeError):
                lifecycle._validate_production_config()
        with (
            patch.object(config, "PRODUCTION_MODE", True),
            patch.object(config, "PUBLIC_BASE_URL", "https://photo.example"),
            patch.object(config, "SECURE_COOKIES", True),
            patch.dict("os.environ", {"WEB_CONCURRENCY": "1"}),
        ):
            lifecycle._validate_production_config()


if __name__ == "__main__":
    unittest.main()
