import json
import os
from unittest.mock import patch
from uuid import UUID

from service.logging_config import EventFormatter
from tests.markdown_fake import MarkdownFake, Reply
from tests.test_api import HttpTestCase


class ObservabilityTests(HttpTestCase):
    def events(self, capture):
        formatter = EventFormatter()
        return [json.loads(formatter.format(record)) for record in capture.records]

    def test_create_and_status_with_different_requests_share_job_id(self):
        source = self.upload()
        body = json.dumps({"fileId": source, "operations": ["extract_text"]})
        with self.assertLogs(level="INFO") as capture:
            status, job, create_headers = self.request_with_headers(
                "POST", "/jobs", body, {"Content-Type": "application/json",
                                        "Idempotency-Key": "observe-001"})
            self.assertEqual(status, 201)
            status, _, read_headers = self.request_with_headers("GET", f"/jobs/{job['id']}")

        self.assertEqual(status, 200)
        create_id = create_headers["X-Correlation-ID"]
        read_id = read_headers["X-Correlation-ID"]
        self.assertNotEqual(create_id, read_id)
        events = self.events(capture)
        self.assertEqual([event["event"] for event in events],
                         ["job.started", "job.finished", "http.response", "http.response"])
        self.assertEqual([event["correlation_id"] for event in events],
                         [create_id, create_id, create_id, read_id])
        self.assertEqual({event["job_id"] for event in events}, {UUID(job["id"]).hex})
        self.assertEqual([event["outcome"] for event in events[:2]], ["running", "succeeded"])
        for event in events[:2]:
            self.assertEqual(event["level"], "INFO")
            self.assertEqual(event["operation"], "extract_text")
            self.assertTrue(event["time"])

    def test_job_crash_does_not_log_document_or_secret(self):
        secret = "ARTIFICIAL_SECRET_721"
        with self.assertLogs(level="INFO") as capture:
            status, source = self.request(
                "POST", f"/files?name={secret}.txt", secret.encode(),
                {"Content-Type": "application/octet-stream", "Authorization": f"Bearer {secret}"})
            self.assertEqual(status, 201)
            with patch("core.tools.ExtractTextTool.execute", side_effect=RuntimeError(secret)):
                response = self.create(source["fileId"], key=secret)

        self.assert_error(response, 500, "TOOL_INTERNAL_ERROR")
        self.assertNotIn(secret, "\n".join(capture.output))
        events = self.events(capture)
        self.assertNotIn(secret, json.dumps(events))
        finished = next(event for event in events if event["event"] == "job.finished")
        self.assertEqual((finished["outcome"], finished["error_code"]),
                         ("failed", "TOOL_INTERNAL_ERROR"))


class ExternalFailureLogsTests(HttpTestCase):
    def server_options(self):
        self.provider = MarkdownFake()
        self.provider.fallback = Reply(status=503)
        self.addCleanup(self.provider.close)
        return {"markdown_url": self.provider.url}

    def test_repeated_markdown_503_has_correlated_failure_events(self):
        status, source = self.request("POST", "/files?name=example.md", b"# Demo",
                                      {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 201)
        body = json.dumps({"fileId": source["fileId"], "operations": ["convert_format"],
                           "outputFormat": "html"})
        with self.assertLogs(level="INFO") as capture:
            status, response, headers = self.request_with_headers(
                "POST", "/jobs", body, {"Content-Type": "application/json",
                                        "Idempotency-Key": "diagnosis-001"})

        self.assert_error((status, response), 502, "MARKDOWN_UNAVAILABLE")
        _, page = self.request("GET", "/jobs")
        job, = page["items"]
        self.assertEqual(job["status"], "failed")
        self.assertNotIn("result", job)
        formatter = EventFormatter()
        lines = [formatter.format(record) for record in capture.records]
        events = [json.loads(line) for line in lines]
        self.assertEqual([event["event"] for event in events],
                         ["job.started", "markdown.attempt_failed", "markdown.attempt_failed",
                          "job.finished", "http.response"])
        self.assertEqual({event["correlation_id"] for event in events}, {headers["X-Correlation-ID"]})
        self.assertEqual(self.provider.correlation_ids, [headers["X-Correlation-ID"]] * 2)
        self.assertEqual({event["job_id"] for event in events}, {UUID(job["id"]).hex})
        self.assertEqual([(event["attempt"], event["upstream_status"]) for event in events[1:3]],
                         [(1, 503), (2, 503)])
        self.assertEqual(events[3]["error_code"], "MARKDOWN_UNAVAILABLE")
        if os.environ.get("SHOW_DIAGNOSTIC_EVENTS") == "1":
            print("\n".join(lines))
