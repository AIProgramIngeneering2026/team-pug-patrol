"""HTTP adapter for GitHub's raw Markdown rendering endpoint."""

from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from core.errors import InvalidInput, ToolError, ToolTimeout

GITHUB_MARKDOWN_URL = "https://api.github.com/markdown/raw"
MAX_INPUT_BYTES = 400_000
MAX_HTML_BYTES = 4_000_000


class MarkdownGatewayError(ToolError):
    http_status = 502


class MarkdownContractError(MarkdownGatewayError):
    code = "MARKDOWN_RESPONSE_INVALID"


class MarkdownUnavailable(MarkdownGatewayError):
    code = "MARKDOWN_UNAVAILABLE"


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
        context.check_deadline()
        connection = self.connection_type(self.host, self.port, timeout=3.0)
        try:
            connection.request("POST", self.path, markdown, {
                "Content-Type": "text/plain; charset=utf-8",
                "Accept": "text/html",
                "User-Agent": "team-pug-patrol",
            })
            with connection.getresponse() as response:
                body = response.read(MAX_HTML_BYTES + 1)
                media_types = response.headers.get_all("Content-Type", [])
                if (response.status != 200 or len(media_types) != 1
                        or response.headers.get_content_type() != "text/html"):
                    raise MarkdownContractError()
        except TimeoutError:
            raise ToolTimeout() from None
        except (OSError, HTTPException):
            raise MarkdownUnavailable() from None
        finally:
            connection.close()

        self._validate_html(body)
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
