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
