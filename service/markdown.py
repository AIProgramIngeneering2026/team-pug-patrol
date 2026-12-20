"""HTTP adapter for GitHub's raw Markdown rendering endpoint."""

from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import logging
from socket import SHUT_RDWR
from threading import Event, Thread
from time import monotonic
from urllib.parse import urlsplit

from core.errors import InvalidInput, ToolError, ToolTimeout
from core.events import emit

GITHUB_MARKDOWN_URL = "https://api.github.com/markdown/raw"
MAX_INPUT_BYTES = 400_000
MAX_HTML_BYTES = 4_000_000
ATTEMPT_TIMEOUT = 2.0
TOTAL_TIMEOUT = 3.0
MAX_ATTEMPTS = 2
RETRYABLE_STATUSES = {502, 503, 504}


class MarkdownGatewayError(ToolError):
    http_status = 502


class MarkdownContractError(MarkdownGatewayError):
    code = "MARKDOWN_RESPONSE_INVALID"


class MarkdownUnavailable(MarkdownGatewayError):
    code = "MARKDOWN_UNAVAILABLE"


class RetryableMarkdownFailure(MarkdownUnavailable):
    """Provider or connection failure eligible for a bounded retry."""

    def __init__(self, upstream_status=None):
        super().__init__()
        self.upstream_status = upstream_status


class HtmlFragment(HTMLParser):
    def __init__(self):
        super().__init__()
        self.has_element = False

    def handle_starttag(self, tag, attrs):
        self.has_element = True


class MarkdownRenderer:
    def __init__(self, url):
        endpoint = urlsplit(url)
        if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
            raise ValueError("Markdown endpoint must be an HTTP(S) URL")
        self.connection_type = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        self.host = endpoint.hostname
        self.port = endpoint.port
        self.path = endpoint.path or "/"
        if endpoint.query:
            self.path += "?" + endpoint.query

    def __call__(self, markdown, context):
        if not markdown.strip() or len(markdown) > MAX_INPUT_BYTES:
            raise InvalidInput("fileId", "Markdown must be nonempty and at most 400000 bytes")

        deadline = monotonic() + min(TOTAL_TIMEOUT, context.deadline - context.clock())
        for attempt in range(MAX_ATTEMPTS):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ToolTimeout()
            try:
                body = self._attempt(markdown, min(ATTEMPT_TIMEOUT, remaining),
                                     context.correlation_id)
            except (ToolTimeout, RetryableMarkdownFailure) as error:
                emit(context.logger, "markdown.attempt_failed", level=logging.WARNING,
                     job_id=context.job_id, operation="convert_format",
                     correlation_id=context.correlation_id, attempt=attempt + 1,
                     error_code=error.code, upstream_status=getattr(error, "upstream_status", None))
                if monotonic() >= deadline:
                    raise ToolTimeout() from None
                if attempt + 1 == MAX_ATTEMPTS:
                    raise
            else:
                self._validate_html(body)
                if monotonic() >= deadline:
                    raise ToolTimeout()
                return body

    def _attempt(self, markdown, timeout, correlation_id):
        connection = self.connection_type(self.host, self.port, timeout=timeout)
        result = Future()
        cancelled = Event()
        sockets = []

        def exchange():
            try:
                connection.connect()
                sockets.append(connection.sock)
                if cancelled.is_set():
                    return
                result.set_result(self._read_response(connection, markdown, correlation_id))
            except TimeoutError:
                result.set_exception(ToolTimeout())
            except ConnectionError:
                result.set_exception(RetryableMarkdownFailure())
            except (OSError, HTTPException):
                result.set_exception(MarkdownUnavailable())
            except Exception as error:
                result.set_exception(error)
            finally:
                connection.close()

        # An inactivity timeout alone does not bound DNS or a slowly trickling response.
        Thread(target=exchange, daemon=True).start()
        try:
            return result.result(timeout=timeout)
        except FutureTimeout:
            cancelled.set()
            for sock in sockets:
                try:
                    sock.shutdown(SHUT_RDWR)
                except OSError:
                    pass
            raise ToolTimeout() from None

    def _read_response(self, connection, markdown, correlation_id):
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Accept": "text/html",
            "User-Agent": "team-pug-patrol",
        }
        if correlation_id is not None:
            headers["X-Correlation-ID"] = correlation_id
        connection.request("POST", self.path, markdown, headers)
        with connection.getresponse() as response:
            if response.status in RETRYABLE_STATUSES:
                raise RetryableMarkdownFailure(response.status)
            expected_length = response.length
            body = response.read(MAX_HTML_BYTES + 1)
            media_types = response.headers.get_all("Content-Type", [])
            if (response.status != 200 or len(media_types) != 1
                    or response.headers.get_content_type() != "text/html"):
                raise MarkdownContractError()
            if expected_length is not None and len(body) != expected_length:
                raise MarkdownContractError()
        return body

    @staticmethod
    def _validate_html(body):
        if len(body) > MAX_HTML_BYTES:
            raise MarkdownContractError()
        fragment = HtmlFragment()
        try:
            fragment.feed(body.decode("utf-8"))
            fragment.close()
        except (UnicodeError, ValueError, AssertionError):
            raise MarkdownContractError() from None
        if not fragment.has_element:
            raise MarkdownContractError()
