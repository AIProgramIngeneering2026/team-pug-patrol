"""HTTP adapter for the single-client document processing service."""
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import re
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID, uuid4

from core.advice import AdviceAnalyzer
from core.dispatcher import Dispatcher
from core.errors import CoreError, IdempotencyConflict, InvalidInput, ToolError
from core.events import emit
from core.job import JobState
from core.registry import Registry
from core.storage import FileNotInStorage
from core.tools import CalculateStatisticsTool, ConvertFormatTool, ExtractTextTool

from .advice_storage import AdviceNotFound, AdviceRepository
from .contract import BINARY, JSON, ROUTES, SCHEMAS
from .markdown import MarkdownContractError, MarkdownRenderer, MarkdownUnavailable
from .storage import SQLiteDatabase, SQLiteFileStorage, SQLiteJobRepository

LOG = logging.getLogger(__name__)
ERRORS = {cls.code: cls.http_status for cls in ToolError.__subclasses__()}
ERRORS["SERVICE_RESTARTED"] = 503
ERRORS.update({error.code: error.http_status for error in (MarkdownContractError, MarkdownUnavailable)})
MESSAGES = {
    "INVALID_INPUT": "Invalid request parameters",
    "UNKNOWN_OPERATION": "Unknown operation",
    "UNSUPPORTED_FORMAT": "Unsupported file format",
    "FILE_NOT_FOUND": "File not found",
    "JOB_NOT_FOUND": "Job not found",
    "INVALID_STATE_TRANSITION": "Invalid job state transition",
    "OPERATION_NOT_SUPPORTED": "Job cancellation is not supported",
    "IDEMPOTENCY_KEY_REUSED": "Idempotency key was used with a different request",
    "TOOL_TIMEOUT": "Tool deadline exceeded",
    "TOOL_INTERNAL_ERROR": "Internal tool error",
    "SERVICE_RESTARTED": "Job was interrupted by a service restart",
    "MARKDOWN_RESPONSE_INVALID": "Markdown provider returned an invalid response",
    "MARKDOWN_UNAVAILABLE": "Markdown provider is unavailable",
    "ADVICE_NOT_FOUND": "Advice not found for this job",
    "ADVICE_DECISION_CONFLICT": "The advice already has a different decision",
    "ADVICE_NOT_APPLICABLE": "Advice is available for conversion jobs",
    "ADVICE_JOB_NOT_FINISHED": "Job has not finished",
    "ADVICE_RESPONSE_INVALID": "Advisor returned an invalid response",
    "ADVICE_UNAVAILABLE": "Advisor is unavailable",
}


class ApiError(Exception):
    def __init__(self, status, code, message, field=None):
        self.status = status
        self.body = error_body(code, message, field)


def error_body(code, message, field=None):
    return {"code": code, "message": message,
            "details": {"field": field} if field is not None else {}}


def core_error(code, status, field=None):
    return ApiError(status, code, MESSAGES.get(code, HTTPStatus(status).phrase), field)


def validate(value, schema, field):
    kind = schema["type"]
    expected = {"object": dict, "array": list, "string": str, "integer": int}[kind]
    if type(value) is not expected:
        raise InvalidInput(field, "Invalid request parameters")
    if kind == "object":
        properties = schema["properties"]
        for name in schema["required"]:
            if name not in value:
                raise InvalidInput(name, "Invalid request parameters")
        for name, item in value.items():
            if name not in properties:
                raise InvalidInput(field, "Invalid request parameters")
            validate(item, properties[name], name)
    elif kind == "array":
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise InvalidInput(field, "Invalid request parameters")
        for item in value:
            validate(item, schema["items"], field)
    elif kind == "integer":
        if not schema["minimum"] <= value <= schema["maximum"]:
            raise InvalidInput(field, "Invalid request parameters")
    else:
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            raise InvalidInput(field, "Invalid request parameters")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise InvalidInput(field, "Invalid request parameters")
        if "enum" in schema and value not in schema["enum"]:
            raise InvalidInput(field, "Invalid request parameters")
        if schema.get("format") == "uuid":
            try:
                UUID(value)
            except ValueError:
                raise InvalidInput(field, "Invalid request parameters") from None


def route_pattern(path):
    segments = [
        f"(?P<{part[1:-1]}>[^/]+)" if part.startswith("{") else re.escape(part)
        for part in path.split("/")
    ]
    return re.compile("/".join(segments))


ROUTING = [(route_pattern(route[1]), route) for route in ROUTES]


class Pipeline:
    def __init__(self, db, registry, *, correlation_id=None, advisor=None):
        self.advisor = advisor
        self.advice = AdviceRepository(db)
        self.advice_id = None
        self.jobs = SQLiteJobRepository(db)
        self.files = SQLiteFileStorage(db)
        self.registry = registry
        self.dispatcher = Dispatcher(registry, self.jobs, self.files,
                                     correlation_id=correlation_id)
        self.job_id = None

    def _view(self, job):
        created, updated = self.jobs.timestamps(job.id)
        data = {"id": str(UUID(job.id)), "status": job.state.value,
                "fileId": job.params.get("fileId", job.params.get("textFileId")),
                "operations": [job.operation], "createdAt": created, "updatedAt": updated}
        if job.result is not None:
            data["result"] = job.result
        return data

    def _job_response(self, job, status):
        self.job_id = job.id
        if job.error:
            code = job.error["code"]
            failure = core_error(code, ERRORS.get(code, 500), job.error.get("field"))
            return failure.status, failure.body
        return status, self._view(job)

    def createJob(self, args, body):
        key = args["Idempotency-Key"]
        operation, = body["operations"]
        params = {"textFileId" if operation == "calculate_statistics" else "fileId": body["fileId"]}
        prior = self.jobs.by_key(key)
        if "outputFormat" in body:
            params["targetFormat"] = body["outputFormat"]
        if prior is not None:
            self.job_id = prior.id
            if (prior.operation, prior.params) != (operation, params):
                raise IdempotencyConflict()
            return self._job_response(prior, 200)
        if operation != "convert_format" and "outputFormat" in body:
            raise InvalidInput("outputFormat", "Invalid request parameters")
        job = self.dispatcher.execute(operation, params, key)
        self.job_id = job.id
        self.jobs.flush()
        return self._job_response(job, 201)

    def listJobs(self, args, body):
        jobs = self.jobs.page(args["limit"], args["offset"])
        return 200, {"items": [self._view(job) for job in jobs], **args}

    def getJob(self, args, body):
        self.job_id = UUID(args["jobId"]).hex
        return self._job_response(self.jobs.get(self.job_id), 200)

    def cancelJob(self, args, body):
        self.job_id = UUID(args["jobId"]).hex
        self.dispatcher.cancel(self.job_id)

    def _advice_job(self, args):
        self.job_id = UUID(args["jobId"]).hex
        return self.jobs.get(self.job_id)

    def createAdvice(self, args, body):
        job = self._advice_job(args)
        prior = self.advice.find(job.id)
        if prior is not None:
            self.advice_id = prior["id"]
            return 200, prior
        advice = self.advice.create(job.id, self.advisor.propose(job))
        self.advice_id = advice["id"]
        return 201, advice

    def getAdvice(self, args, body):
        job = self._advice_job(args)
        advice = self.advice.find(job.id)
        if advice is None:
            raise AdviceNotFound()
        self.advice_id = advice["id"]
        return 200, advice

    def decideAdvice(self, args, body):
        _, advice = self.getAdvice(args, body)
        if advice["id"] != str(UUID(args["adviceId"])):
            self.advice_id = None
            raise AdviceNotFound()
        return 200, self.advice.decide(advice, body["choice"], body["comment"])

    def _tool_view(self, name):
        tool = self.registry.get(name)
        return {"name": name, "description": DESCRIPTIONS[name], "inputSchema": tool.input_schema}

    def listTools(self, args, body):
        return 200, {"tools": [self._tool_view(name) for name in self.registry.names()]}

    def getTool(self, args, body):
        name = args["toolName"]
        if name not in self.registry.names():
            raise ApiError(404, "TOOL_NOT_FOUND", "Tool not found")
        return 200, self._tool_view(name)

    def uploadFile(self, args, body):
        return 201, {"fileId": self.files.put(args["name"], body)}

    def getFile(self, args, body):
        try:
            return 200, self.files.get(args["fileId"]).content
        except FileNotInStorage:
            raise ApiError(404, "FILE_NOT_FOUND", "File not found") from None


DESCRIPTIONS = {
    "extract_text": "Extract UTF-8 text",
    "calculate_statistics": "Count words, characters, sentences and paragraphs",
    "convert_format": "Convert a document to another format",
}


class Handler(BaseHTTPRequestHandler):
    def handle_one_request(self):
        self.correlation_id = uuid4().hex
        self.job_id = None
        self.operation = None
        self.advice_id = None
        super().handle_one_request()

    def log_message(self, format, *args):
        # The default access log includes the raw request target.
        pass

    def _send(self, status, payload):
        binary = isinstance(payload, bytes)
        data = payload if binary else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", BINARY if binary else JSON)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Correlation-ID", self.correlation_id)
        self.send_header("X-Content-Type-Options", "nosniff")
        if binary:
            self.send_header("Content-Disposition", "attachment")
        level = logging.ERROR if status >= 500 else logging.INFO
        emit(LOG, "http.response", level=level, correlation_id=self.correlation_id,
             job_id=self.job_id, advice_id=self.advice_id, route=self.operation, status=status,
             error_code=payload.get("code") if status >= 400 else None)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            code = 405
        self.close_connection = True
        self._send(code, error_body(HTTPStatus(code).name, HTTPStatus(code).phrase))

    def _arguments(self, parameters, path, query):
        arguments = {}
        sources = {"path": path, "header": self.headers, "query": query}
        for spec in parameters:
            name, location, schema = spec["name"], spec["in"], spec["schema"]
            source = sources[location]
            if location == "header":
                values = source.get_all(name, [])
            elif location == "path":
                values = [unquote(source[name])]
            else:
                values = source.get(name, [])
            if not values and not spec["required"]:
                arguments[name] = schema["default"]
                continue
            if len(values) != 1:
                raise InvalidInput(name, "Invalid request parameters")
            value = values[0]
            if schema["type"] == "integer":
                if not re.fullmatch(r"-?[0-9]{1,19}", value):
                    raise InvalidInput(name, "Invalid request parameters")
                value = int(value)
            validate(value, schema, name)
            arguments[name] = value
        return arguments

    def _body(self, body_spec):
        if body_spec is None:
            return None
        media, schema_ref, max_bytes = body_spec
        if self.headers.get_content_type() != media or "Content-Type" not in self.headers:
            raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", f"Expected {media}")
        if self.headers.get("Transfer-Encoding") is not None:
            raise ApiError(400, "INVALID_BODY", "Transfer-Encoding is unsupported")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            raise ApiError(411, "LENGTH_REQUIRED", "Content-Length is required")
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,19}", lengths[0]):
            raise ApiError(400, "INVALID_BODY", "Invalid Content-Length")
        size = int(lengths[0])
        if size > max_bytes:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", f"Maximum body size is {max_bytes} bytes")
        data = self.rfile.read(size)
        if len(data) != size:
            raise ApiError(400, "INVALID_BODY", "Incomplete request body")
        if media == BINARY:
            return data
        try:
            value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            raise ApiError(400, "INVALID_JSON", "Expected a UTF-8 JSON object") from None
        validate(value, SCHEMAS[schema_ref["$ref"].rsplit("/", 1)[-1]], "body")
        return value

    def _dispatch(self):
        try:
            uri = urlsplit(self.path)
            query = parse_qs(uri.query, keep_blank_values=True, max_num_fields=64)
        except ValueError:
            raise core_error("INVALID_INPUT", 400, "url") from None
        allowed = []
        for pattern, (method, _, operation, parameters, body_spec, _, _) in ROUTING:
            matched = pattern.fullmatch(uri.path)
            if matched is None:
                continue
            allowed.append(method)
            if self.command != method:
                continue
            self.operation = operation
            try:
                arguments = self._arguments(parameters, matched.groupdict(), query)
            except InvalidInput as exc:
                raise core_error(exc.code, 400, exc.field) from None
            body = self._body(body_spec)
            if operation == "liveness":
                return 200, {"status": "alive"}
            if operation == "readiness":
                if self.server.database.ready():
                    return 200, {"status": "ready"}
                raise ApiError(503, "DATABASE_UNAVAILABLE", "Database is unavailable")
            with self.server.database.transaction(write=method in ("POST", "PUT")) as db:
                pipeline = Pipeline(db, self.server.registry, correlation_id=self.correlation_id,
                                    advisor=self.server.advisor)
                try:
                    return getattr(pipeline, operation)(arguments, body)
                finally:
                    self.job_id = pipeline.job_id
                    self.advice_id = pipeline.advice_id
        if allowed:
            raise ApiError(405, "METHOD_NOT_ALLOWED", "Method not allowed")
        raise ApiError(404, "NOT_FOUND", "Route not found")

    def _handle(self):
        try:
            status, payload = self._dispatch()
        except ApiError as exc:
            status, payload = exc.status, exc.body
        except CoreError as exc:
            status = exc.http_status
            payload = core_error(exc.code, status, exc.field).body
        except Exception:
            status, payload = 500, error_body("INTERNAL_ERROR", "Internal server error")
        self._send(status, payload)

    do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = do_HEAD = do_OPTIONS = _handle


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


def make_server(database, port=8080, *, host="127.0.0.1", markdown_url=None, advisor=None):
    registry = Registry()
    renderer = MarkdownRenderer(markdown_url) if markdown_url else None
    for tool in (ExtractTextTool(), CalculateStatisticsTool(), ConvertFormatTool(renderer)):
        registry.register(tool)
    if isinstance(database, str) and database.startswith(("postgresql://", "postgres://")):
        from .postgres import PostgresDatabase

        database = PostgresDatabase(database)
    else:
        database = SQLiteDatabase(database)
    database.migrate()
    server = ThreadingHTTPServer((host, port), Handler)
    try:
        with database.transaction(write=True) as db:
            pipeline = Pipeline(db, registry)
            pipeline.dispatcher.recover_interrupted()
            pipeline.jobs.flush()
    except BaseException:
        server.server_close()
        raise
    server.database = database
    server.registry = registry
    server.advisor = AdviceAnalyzer() if advisor is None else advisor
    return server
