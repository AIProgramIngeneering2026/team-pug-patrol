"""Scriptable loopback HTTP server for Markdown integration tests."""

from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread


@dataclass(frozen=True)
class Reply:
    status: int = 200
    content_type: str | None = "text/html; charset=utf-8"
    body: bytes = b"<h1>Title</h1>"
    stall: bool = False
    declared_length: int | None = None


class MarkdownFake:
    def __init__(self):
        self.requests = []
        self.correlation_ids = []
        self.replies = deque()
        self.fallback = Reply()
        self.release = Event()
        self.lock = Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                body = self.rfile.read(length)
                with fake.lock:
                    fake.requests.append((self.path, body))
                    fake.correlation_ids.append(self.headers.get("X-Correlation-ID"))
                    reply = fake.replies.popleft() if fake.replies else fake.fallback
                if reply.stall:
                    fake.release.wait(timeout=10)
                    return
                self.send_response(reply.status)
                if reply.content_type is not None:
                    self.send_header("Content-Type", reply.content_type)
                length = len(reply.body) if reply.declared_length is None else reply.declared_length
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(reply.body)

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/markdown/raw"

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
