from time import monotonic

from tests.markdown_fake import MarkdownFake, Reply
from tests.test_api import HttpTestCase


class MarkdownTests(HttpTestCase):
    def server_options(self):
        self.provider = MarkdownFake()
        self.addCleanup(self.provider.close)
        return {"markdown_url": self.provider.url}

    def convert_markdown(self, key="markdown-001"):
        status, source = self.request("POST", "/files?name=example.md", b"# Title",
                                      {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 201)
        return self.create(source["fileId"], "convert_format", key, outputFormat="html")

    def assert_conversion_rejected(self, reply, status=502, code="MARKDOWN_RESPONSE_INVALID"):
        self.assert_error(reply, status, code)
        page_status, page = self.request("GET", "/jobs")
        self.assertEqual(page_status, 200)
        job = page["items"][-1]
        self.assertEqual(job["status"], "failed")
        self.assertNotIn("result", job)

    def test_conversion_with_valid_provider_reply_returns_rendered_file(self):
        status, job = self.convert_markdown()

        self.assertEqual(status, 201)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["result"]["data"], {"format": "html"})
        output = job["result"]["output_file_id"]
        self.assertEqual(self.request("GET", "/files/" + output), (200, b"<h1>Title</h1>"))
        self.assertEqual(self.provider.requests, [("/markdown/raw", b"# Title")])

    def test_conversion_with_invalid_status_or_headers_rejects_readable_html(self):
        cases = [(201, "text/html"), (200, "text/plain"), (200, None)]
        for index, (status, content_type) in enumerate(cases):
            with self.subTest(status=status, content_type=content_type):
                self.provider.replies.append(Reply(status, content_type, b"<h1>Readable HTML</h1>"))

                self.assert_conversion_rejected(self.convert_markdown(f"markdown-{index:03d}"))

    def test_conversion_with_plain_text_labeled_html_fails_without_result(self):
        self.provider.replies.append(Reply(body=b"Provider error: rendering failed"))

        self.assert_conversion_rejected(self.convert_markdown())

    def test_conversion_with_truncated_html_fails_without_result(self):
        self.provider.replies.append(Reply(body=b"<h1>Title</h1>", declared_length=100))

        self.assert_conversion_rejected(self.convert_markdown())

        self.assertEqual(len(self.provider.requests), 1)

    def test_conversion_after_retryable_status_retries_and_succeeds(self):
        self.provider.replies.extend([Reply(status=503), Reply()])

        status, job = self.convert_markdown()

        self.assertEqual(status, 201, job)
        self.assertEqual(job["status"], "succeeded")
        output = job["result"]["output_file_id"]
        self.assertEqual(self.request("GET", "/files/" + output), (200, b"<h1>Title</h1>"))
        self.assertEqual(self.provider.requests, [("/markdown/raw", b"# Title")] * 2)

    def test_conversion_after_permanent_refusal_does_not_retry(self):
        self.provider.replies.extend([Reply(status=400), Reply()])

        self.assert_conversion_rejected(self.convert_markdown())

        self.assertEqual(len(self.provider.requests), 1)

    def test_conversion_with_repeated_temporary_failure_stops_at_attempt_limit(self):
        self.provider.replies.extend([Reply(status=503), Reply(status=503), Reply()])

        self.assert_conversion_rejected(self.convert_markdown(), 502, "MARKDOWN_UNAVAILABLE")

        self.assertEqual(len(self.provider.requests), 2)

    def test_conversion_after_first_attempt_stalls_retries_within_budget(self):
        self.provider.replies.extend([Reply(stall=True), Reply()])

        status, job = self.convert_markdown()

        self.assertEqual(status, 201, job)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(len(self.provider.requests), 2)

    def test_conversion_when_both_attempts_stall_stops_at_operation_deadline(self):
        self.provider.fallback = Reply(stall=True)
        started = monotonic()

        reply = self.convert_markdown()
        elapsed = monotonic() - started

        self.assert_conversion_rejected(reply, 504, "TOOL_TIMEOUT")
        self.assertEqual(len(self.provider.requests), 2)
        self.assertLess(elapsed, 3.8, f"Job took {elapsed:.2f} seconds")
