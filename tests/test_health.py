import unittest
from unittest.mock import patch

from scripts.verify_deployment import wait_ready
from tests.test_api import HttpTestCase


class HealthTests(HttpTestCase):
    def test_probes_when_database_disappears_and_returns(self):
        self.assertEqual(self.request("GET", "/health/ready"), (200, {"status": "ready"}))
        saved = self.database.with_suffix(".offline")
        self.database.rename(saved)
        try:
            self.assert_error(self.request("GET", "/health/ready"), 503, "DATABASE_UNAVAILABLE")
            self.assertEqual(self.request("GET", "/health/live"), (200, {"status": "alive"}))
            self.assertFalse(self.database.exists())
        finally:
            saved.rename(self.database)
        self.assertEqual(self.request("GET", "/health/ready"), (200, {"status": "ready"}))


class DeploymentReadinessTests(unittest.TestCase):
    def test_wait_ready_retries_a_connection_reset(self):
        responses = [ConnectionResetError(), (200, {"status": "ready"})]
        with patch("scripts.verify_deployment.request", side_effect=responses) as request:
            with patch("scripts.verify_deployment.sleep"):
                wait_ready("http://127.0.0.1:8080")

        self.assertEqual(request.call_count, 2)
