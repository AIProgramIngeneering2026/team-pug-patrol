import unittest

from core.advice import (
    AdviceAnalyzer, AdviceInvalid, AdviceJobNotFinished, AdviceNotApplicable,
    AdviceUnavailable, MockConversionAdvisor,
)
from core.errors import ToolTimeout
from core.job import Job
from core.storage import FileNotInStorage
from core.tool import ToolResult


class RecordingAdvisor(MockConversionAdvisor):
    def __init__(self):
        self.calls = []
        self.reply = None

    def execute(self, input, context):
        self.calls.append((dict(input), context))
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply is not None:
            return self.reply
        return super().execute(input, context)


def completed_job(error=None):
    job = Job("convert_format", {"fileId": "PRIVATE-DOCUMENT", "targetFormat": "html"},
              idempotency_key="PRIVATE-KEY")
    job.start()
    if error is None:
        job.succeed({"output_file_id": "PRIVATE-OUTPUT", "data": {"text": "PRIVATE-CONTENT"}})
    else:
        job.fail(error)
    return job


class AdviceTests(unittest.TestCase):
    def test_completed_jobs_receive_advice_from_their_known_facts(self):
        cases = [
            (None, "inspect_output", {"field": "job_status", "value": "succeeded"}),
            ({"code": "TOOL_TIMEOUT"}, "check_provider",
             {"field": "error_code", "value": "TOOL_TIMEOUT"}),
            ({"code": "FILE_NOT_FOUND"}, "review_input",
             {"field": "error_code", "value": "FILE_NOT_FOUND"}),
        ]
        for error, action, fact in cases:
            with self.subTest(action=action):
                job = completed_job(error)
                before = job.state, job.history, job.result, job.error
                proposal = AdviceAnalyzer().propose(job)
                self.assertEqual(proposal["action"], action)
                self.assertEqual(proposal["evidence"], [fact])
                self.assertEqual((job.state, job.history, job.result, job.error), before)

    def test_tool_receives_only_allowed_fields_and_an_empty_file_store(self):
        tool = RecordingAdvisor()
        job = completed_job({"code": "PRIVATE-UNKNOWN-CODE", "message": "PRIVATE-TEXT"})

        AdviceAnalyzer(tool).propose(job)

        (facts, context), = tool.calls
        self.assertEqual(facts, {"job_status": "failed", "error_code": "OTHER"})
        self.assertNotEqual(context.job_id, job.id)
        with self.assertRaises(FileNotInStorage):
            context.file_storage.get("PRIVATE-DOCUMENT")

    def test_unfinished_and_unsupported_jobs_do_not_call_advisor(self):
        tool = RecordingAdvisor()
        analyzer = AdviceAnalyzer(tool)
        running = Job("convert_format", {})
        running.start()

        with self.assertRaises(AdviceJobNotFinished):
            analyzer.propose(running)
        with self.assertRaises(AdviceNotApplicable):
            analyzer.propose(Job("extract_text", {}))
        self.assertEqual(tool.calls, [])

    def test_invalid_proposals_are_rejected_before_handoff(self):
        valid = {"action": "inspect_output", "reason": "Проверить файл",
                 "confidence": 1, "evidence": [{"field": "job_status", "value": "succeeded"}]}
        cases = {
            "wrong_object": {},
            "unexpected_file": ToolResult("unrequested-file", valid),
            "forbidden_action": ToolResult(data={**valid, "action": "rerun_job"}),
            "empty_reason": ToolResult(data={**valid, "reason": "  "}),
            "invented_fact": ToolResult(data={**valid, "evidence": [
                {"field": "job_status", "value": "failed"}]}),
            "foreign_field": ToolResult(data={**valid, "evidence": [
                {"field": "operator_approved", "value": "yes"}]}),
            "empty_evidence": ToolResult(data={**valid, "evidence": []}),
            "excess_confidence": ToolResult(data={**valid, "confidence": 1.01}),
            "boolean_confidence": ToolResult(data={**valid, "confidence": True}),
            "nan_confidence": ToolResult(data={**valid, "confidence": float("nan")}),
            "forged_decision": ToolResult(data={**valid, "decision": "accept"}),
            "forged_status": ToolResult(data={**valid, "status": "succeeded"}),
        }
        for name, response in cases.items():
            with self.subTest(name=name):
                tool = RecordingAdvisor()
                tool.reply = response
                analyzer = AdviceAnalyzer(tool)
                job = completed_job()
                with self.assertRaises(AdviceInvalid):
                    analyzer.propose(job)
                tool.reply = ToolResult(data=valid)
                self.assertEqual(analyzer.propose(job), valid)

    def test_timeout_and_unexpected_failure_allow_a_later_analysis(self):
        for error, expected in [(TimeoutError(), ToolTimeout), (RuntimeError(), AdviceUnavailable)]:
            with self.subTest(error=type(error).__name__):
                tool = RecordingAdvisor()
                tool.reply = error
                analyzer = AdviceAnalyzer(tool)
                job = completed_job()
                with self.assertRaises(expected):
                    analyzer.propose(job)
                tool.reply = None
                self.assertEqual(analyzer.propose(job)["action"], "inspect_output")

    def test_agent_cannot_turn_a_mutated_input_into_evidence(self):
        class MutatingAdvisor(MockConversionAdvisor):
            def execute(self, input, context):
                input["job_status"] = "failed"
                return ToolResult(data={
                    "action": "inspect_output",
                    "reason": "Review result",
                    "confidence": 0.8,
                    "evidence": [{"field": "job_status", "value": input["job_status"]}],
                })

        with self.assertRaises(AdviceInvalid):
            AdviceAnalyzer(MutatingAdvisor()).propose(completed_job())

    def test_late_valid_response_is_discarded(self):
        tool = RecordingAdvisor()
        times = iter((0.0, 0.1, 0.2, 2.0))
        with self.assertRaises(ToolTimeout):
            AdviceAnalyzer(tool, timeout_seconds=2.0, clock=lambda: next(times)).propose(completed_job())
