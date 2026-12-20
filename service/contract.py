"""Route metadata shared by the HTTP adapter and OpenAPI exporter."""
import json

from core.advice import ADVICE_ACTIONS
from core.job import JobState
from core.tools._common import MAX_FILE_BYTES

JSON_LIMIT = 16_384
FILE_ID = {"type": "string", "pattern": "^[a-f0-9]{32}$"}
FILE_NAME = {"type": "string", "pattern": r"^[^/\\\x00-\x1f\x7f]{1,255}$"}
KEY = {"type": "string", "pattern": "^[!-~]{8,128}$", "minLength": 8, "maxLength": 128}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}
OFFSET = {"type": "integer", "minimum": 0, "maximum": 2**63 - 1, "default": 0}
JSON = "application/json"
BINARY = "application/octet-stream"

# Keep OpenAPI descriptions stable across Python versions.
OPENAPI_STATUS_DESCRIPTIONS = {413: "Content Too Large", 422: "Unprocessable Content"}


def obj(properties, required=(), **options):
    schema = {"type": "object", "properties": properties, **options}
    if required:
        schema["required"] = list(required)
    return schema


def ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


STRING = {"type": "string"}
OBJECT = {"type": "object"}
OPERATIONS = {
    "type": "array", "minItems": 1, "maxItems": 1,
    "items": {**STRING, "description": "Supported tools are listed by GET /tools."},
}
CREATE = obj({
    "fileId": FILE_ID,
    "operations": OPERATIONS,
    "outputFormat": {**STRING, "enum": ["txt", "pdf", "docx", "html"],
                     "description": "Required for convert_format and disallowed for other tools."},
}, ("fileId", "operations"), additionalProperties=False)
CHOICE = {**STRING, "enum": ["accept", "reject"]}
COMMENT = {**STRING, "minLength": 1, "maxLength": 1000}
DECISION_REQUEST = obj({"choice": CHOICE, "comment": COMMENT}, ("choice", "comment"),
                       additionalProperties=False)
UUID_SCHEMA = {**STRING, "format": "uuid"}
DATE_TIME = {**STRING, "format": "date-time"}
SCHEMAS = {
    "DecisionRequest": DECISION_REQUEST,
    "AdviceEvidence": obj({"field": {**STRING, "enum": ["job_status", "error_code"]},
                          "value": STRING}, ("field", "value"), additionalProperties=False),
    "AdviceProposal": obj({
        "action": {**STRING, "enum": sorted(ADVICE_ACTIONS)},
        "reason": {**STRING, "minLength": 1, "maxLength": 500},
        "evidence": {"type": "array", "minItems": 1, "maxItems": 2, "items": ref("AdviceEvidence")},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    }, ("action", "reason", "evidence", "confidence"), additionalProperties=False),
    "Advice": obj({
        "id": UUID_SCHEMA,
        "jobId": UUID_SCHEMA,
        "createdAt": DATE_TIME,
        "status": {**STRING, "enum": ["pending", "decided"]},
        "proposal": ref("AdviceProposal"),
        "decision": obj({"choice": CHOICE, "comment": COMMENT, "decidedAt": DATE_TIME},
                        ("choice", "comment", "decidedAt"), nullable=True,
                        additionalProperties=False),
    }, ("id", "jobId", "createdAt", "status", "proposal", "decision"), additionalProperties=False),
    "Liveness": obj({"status": {**STRING, "enum": ["alive"]}}, ("status",)),
    "Readiness": obj({"status": {**STRING, "enum": ["ready"]}}, ("status",)),
    "CreateJobRequest": CREATE,
    "Error": obj({"code": STRING, "message": STRING, "details": OBJECT},
                 ("code", "message", "details"), additionalProperties=False),
    "Result": obj({"output_file_id": FILE_ID, "data": OBJECT}, ("data",)),
    "Job": obj({
        "id": {**STRING, "format": "uuid"},
        "status": {**STRING, "enum": [state.value for state in JobState]},
        "fileId": FILE_ID,
        "operations": OPERATIONS,
        "result": ref("Result"),
        "createdAt": {**STRING, "format": "date-time"},
        "updatedAt": {**STRING, "format": "date-time"},
    }, ("id", "status", "fileId", "operations", "createdAt", "updatedAt")),
    "JobPage": obj({"items": {"type": "array", "items": ref("Job")},
                    "limit": LIMIT, "offset": OFFSET}, ("items", "limit", "offset")),
    "Tool": obj({"name": STRING, "description": STRING, "inputSchema": OBJECT},
                ("name", "description", "inputSchema")),
    "Tools": obj({"tools": {"type": "array", "items": ref("Tool")}}, ("tools",)),
    "UploadedFile": obj({"fileId": FILE_ID}, ("fileId",)),
}


def param(location, name, schema, required=True):
    return {"in": location, "name": name, "required": required, "schema": schema}


JOB_ID = param("path", "jobId", UUID_SCHEMA)
ADVICE_ID = param("path", "adviceId", UUID_SCHEMA)
# method, path, operation, parameters, request media/schema/limit, successful responses, error statuses
ROUTES = (
    ("GET", "/health/live", "liveness", [], None, {200: "Liveness"}, ()),
    ("GET", "/health/ready", "readiness", [], None, {200: "Readiness"}, (503,)),
    ("POST", "/jobs", "createJob", [param("header", "Idempotency-Key", KEY)],
     (JSON, ref("CreateJobRequest"), JSON_LIMIT), {201: "Job", 200: "Job"},
     (400, 409, 411, 413, 415, 422, 502, 503, 504)),
    ("GET", "/jobs", "listJobs",
     [param("query", "limit", LIMIT, False), param("query", "offset", OFFSET, False)],
     None, {200: "JobPage"}, (400,)),
    ("GET", "/jobs/{jobId}", "getJob", [JOB_ID], None, {200: "Job"}, (400, 404, 422, 502, 503, 504)),
    ("DELETE", "/jobs/{jobId}", "cancelJob", [JOB_ID], None, {}, (400, 404, 409)),
    ("POST", "/jobs/{jobId}/advice", "createAdvice", [JOB_ID], None,
     {200: "Advice", 201: "Advice"}, (400, 404, 409, 502, 504)),
    ("GET", "/jobs/{jobId}/advice", "getAdvice", [JOB_ID], None,
     {200: "Advice"}, (400, 404)),
    ("PUT", "/jobs/{jobId}/advice/{adviceId}/decision", "decideAdvice", [JOB_ID, ADVICE_ID],
     (JSON, ref("DecisionRequest"), JSON_LIMIT), {200: "Advice"},
     (400, 404, 409, 411, 413, 415, 422)),
    ("GET", "/tools", "listTools", [], None, {200: "Tools"}, ()),
    ("GET", "/tools/{toolName}", "getTool", [param("path", "toolName", STRING)],
     None, {200: "Tool"}, (404,)),
    ("POST", "/files", "uploadFile", [param("query", "name", FILE_NAME)],
     (BINARY, {**STRING, "format": "binary"}, MAX_FILE_BYTES), {201: "UploadedFile"},
     (400, 411, 413, 415)),
    ("GET", "/files/{fileId}", "getFile", [param("path", "fileId", FILE_ID)],
     None, {200: None}, (400, 404)),
)


def openapi():
    from http import HTTPStatus

    paths = {}
    for method, path, operation, parameters, body, successes, errors in ROUTES:
        responses = {}
        for status, name in successes.items():
            media = JSON if name else BINARY
            schema = ref(name) if name else {**STRING, "format": "binary"}
            responses[str(status)] = {
                "description": "Existing Job returned" if operation == "createJob" and status == 200
                else HTTPStatus(status).phrase,
                "content": {media: {"schema": schema}},
            }
        for status in (*errors, 500):
            responses[str(status)] = {
                "description": OPENAPI_STATUS_DESCRIPTIONS.get(status, HTTPStatus(status).phrase),
                "content": {JSON: {"schema": ref("Error")}},
            }
        for response in responses.values():
            response["headers"] = {
                "X-Correlation-ID": {
                    "description": "Server-generated identifier for this HTTP request",
                    "schema": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                },
            }
        spec = {"operationId": operation, "parameters": parameters, "responses": responses}
        if body:
            media, schema, max_bytes = body
            spec["requestBody"] = {
                "required": True, "description": f"Maximum body size: {max_bytes} bytes.",
                "content": {media: {"schema": schema}},
            }
        paths.setdefault(path, {})[method.lower()] = spec
    return {
        "openapi": "3.0.3",
        "info": {"title": "Document Processing Pipeline API", "version": "1.0.0",
                 "description": "Single-client prototype. Each Job runs one tool synchronously."},
        "servers": [{"url": "http://127.0.0.1:8080"}],
        "paths": paths,
        "components": {"schemas": SCHEMAS},
    }


if __name__ == "__main__":
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "docs/api/openapi.yaml"
    path.write_text(json.dumps(openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
