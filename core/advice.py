"""Prepare and verify an operator recommendation for a completed conversion."""
import logging
import time

from .errors import CoreError, ToolError, ToolTimeout
from .job import JobState
from .storage import InMemoryFileStorage
from .tool import Tool, ToolContext, ToolResult

ADVICE_ACTIONS = frozenset({"inspect_output", "review_input", "check_provider"})
PROVIDER_ERRORS = frozenset({"MARKDOWN_UNAVAILABLE", "MARKDOWN_RESPONSE_INVALID", "TOOL_TIMEOUT"})
KNOWN_ERRORS = PROVIDER_ERRORS | {
    "INVALID_INPUT", "UNSUPPORTED_FORMAT", "FILE_NOT_FOUND", "TOOL_INTERNAL_ERROR",
    "SERVICE_RESTARTED",
}


class AdviceNotApplicable(CoreError):
    code = "ADVICE_NOT_APPLICABLE"
    http_status = 409


class AdviceJobNotFinished(CoreError):
    code = "ADVICE_JOB_NOT_FINISHED"
    http_status = 409


class AdviceInvalid(ToolError):
    code = "ADVICE_RESPONSE_INVALID"
    http_status = 502


class AdviceUnavailable(ToolError):
    code = "ADVICE_UNAVAILABLE"
    http_status = 502


class MockConversionAdvisor(Tool):
    name = "mock_conversion_advisor"
    input_schema = {
        "type": "object",
        "required": ["job_status"],
        "additionalProperties": False,
        "properties": {
            "job_status": {"type": "string", "enum": ["succeeded", "failed", "rejected"]},
            "error_code": {"type": "string", "enum": sorted(KNOWN_ERRORS | {"OTHER"})},
        },
    }

    def execute(self, input, context):
        context.check_deadline()
        if input["job_status"] == "succeeded":
            action = "inspect_output"
            reason = "Проверьте, что выходной файл открывается и имеет ожидаемый формат."
            field = "job_status"
        elif input["error_code"] in PROVIDER_ERRORS:
            action = "check_provider"
            reason = "Сверьте состояние и журнал внешнего преобразователя."
            field = "error_code"
        else:
            action = "review_input"
            reason = "Проверьте доступность входного файла и параметры преобразования."
            field = "error_code"
        return ToolResult(data={
            "action": action,
            "reason": reason,
            "evidence": [{"field": field, "value": input[field]}],
            "confidence": 0.8,
        })


class AdviceAnalyzer:
    def __init__(self, tool=None, *, timeout_seconds=2.0, clock=time.monotonic):
        self.tool = MockConversionAdvisor() if tool is None else tool
        self.timeout_seconds = timeout_seconds
        self.clock = clock

    def propose(self, job):
        if job.operation != "convert_format":
            raise AdviceNotApplicable()
        if not job.is_terminal:
            raise AdviceJobNotFinished()

        facts = {"job_status": job.state.value}
        if job.state is not JobState.SUCCEEDED:
            code = (job.error or {}).get("code")
            facts["error_code"] = code if isinstance(code, str) and code in KNOWN_ERRORS else "OTHER"

        context = ToolContext("advice", InMemoryFileStorage(), logging.getLogger("core.advice"),
                              self.clock() + self.timeout_seconds, self.clock)
        context.check_deadline()
        try:
            response = self.tool.execute(dict(facts), context)
        except (ToolTimeout, TimeoutError):
            raise ToolTimeout() from None
        except Exception:
            raise AdviceUnavailable() from None
        context.check_deadline()
        return validate_advice(response, facts)


def validate_advice(response, facts):
    if not isinstance(response, ToolResult) or response.output_file_id is not None:
        raise AdviceInvalid()
    data = response.data
    if not isinstance(data, dict) or set(data) != {"action", "reason", "evidence", "confidence"}:
        raise AdviceInvalid()

    action, reason = data["action"], data["reason"]
    confidence, evidence = data["confidence"], data["evidence"]
    if not isinstance(action, str) or action not in ADVICE_ACTIONS:
        raise AdviceInvalid()
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise AdviceInvalid()
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        raise AdviceInvalid()
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= len(facts):
        raise AdviceInvalid()

    verified = {}
    for item in evidence:
        if not isinstance(item, dict) or set(item) != {"field", "value"}:
            raise AdviceInvalid()
        field, value = item["field"], item["value"]
        if (not isinstance(field, str) or field in verified or field not in facts
                or not isinstance(value, str) or value != facts[field]):
            raise AdviceInvalid()
        verified[field] = value
    return {
        "action": action,
        "reason": reason,
        "evidence": [{"field": field, "value": value} for field, value in verified.items()],
        "confidence": confidence,
    }
