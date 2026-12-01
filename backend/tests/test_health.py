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
            patch.object(main, "MIN_FREE_STORAGE_BYTES", 0),
            patch.object(main.app.state, "observer", _Observer(True), create=True),
            patch.object(main.app.state, "cleanup_task", _RunningTask(), create=True),
            patch.object(main.app.state, "perf_task", _RunningTask(), create=True),
        ):
            response = asyncio.run(main.health_ready())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["status"], "ready")

    def test_readiness_returns_service_unavailable_when_watcher_stops(self):
        with (
            patch.object(main, "MIN_FREE_STORAGE_BYTES", 0),
            patch.object(main.app.state, "observer", _Observer(False), create=True),
            patch.object(main.app.state, "cleanup_task", _RunningTask(), create=True),
            patch.object(main.app.state, "perf_task", _RunningTask(), create=True),
        ):
            response = asyncio.run(main.health_ready())

        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
