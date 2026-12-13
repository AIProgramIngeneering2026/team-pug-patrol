from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from tests.test_api import HttpTestCase


class MarkdownTests(HttpTestCase):
    def server_options(self):
        self.reply = (200, "text/html; charset=utf-8", b"<h1>Title</h1>")
        self.requests = []
        test = self

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                test.requests.append((self.path, self.rfile.read(length)))
                status, content_type, body = test.reply
                self.send_response(status)
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        thread = Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()

        def stop_provider():
            provider.shutdown()
            thread.join()
            provider.server_close()

        self.addCleanup(stop_provider)
        return {"markdown_url": f"http://127.0.0.1:{provider.server_port}/markdown/raw"}

    def convert_markdown(self, key="markdown-001"):
        status, source = self.request("POST", "/files?name=example.md", b"# Title",
                                      {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 201)
        return self.create(source["fileId"], "convert_format", key, outputFormat="html")

    def assert_conversion_rejected(self, reply):
        self.assert_error(reply, 502, "MARKDOWN_RESPONSE_INVALID")
        status, page = self.request("GET", "/jobs")
        self.assertEqual(status, 200)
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
        self.assertEqual(self.requests, [("/markdown/raw", b"# Title")])

    def test_conversion_with_invalid_status_or_headers_rejects_readable_html(self):
        cases = [(201, "text/html"), (200, "text/plain"), (200, None)]
        for index, (status, content_type) in enumerate(cases):
            with self.subTest(status=status, content_type=content_type):
                self.reply = (status, content_type, b"<h1>Readable HTML</h1>")
                self.assert_conversion_rejected(self.convert_markdown(f"markdown-{index:03d}"))

    def test_conversion_with_plain_text_labeled_html_fails_without_result(self):
        self.reply = (200, "text/html", b"Provider error: rendering failed")

        self.assert_conversion_rejected(self.convert_markdown())
