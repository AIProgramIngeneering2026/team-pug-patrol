import unittest

from core import JobState, Registry
from core.errors import UnknownOperation
from core.tools._common import MAX_FILE_BYTES
from tests.helpers import CountingTool, CrashingTool, make_env


class UnknownOperationAndBadParams(unittest.TestCase):
    def test_submit_with_unknown_operation_raises_without_creating_job(self):
        d, jobs, _ = make_env()

        with self.assertRaises(UnknownOperation) as cm:
            d.submit("translate", {})

        self.assertEqual(cm.exception.code, "UNKNOWN_OPERATION")
        self.assertEqual(jobs.list_all(), [])

    def test_execute_with_invalid_parameters_rejects_job_and_identifies_field(self):
        cases = {
            "missing": ("extract_text", {}, "fileId"),
            "wrong_type": ("extract_text", {"fileId": 123}, "fileId"),
            "extra": ("calculate_statistics", {"textFileId": "a", "extra": 1}, "extra"),
        }
        for case, (operation, params, field) in cases.items():
            with self.subTest(case=case):
                dispatcher, _, _ = make_env()

                job = dispatcher.execute(operation, params)

                self.assertEqual(job.state, JobState.REJECTED)
                self.assertEqual((job.error["code"], job.error["field"]), ("INVALID_INPUT", field))
                self.assertIsNone(job.result)

    def test_rejected_job_never_runs(self):
        d, _, _ = make_env()
        job = d.execute("extract_text", {})
        from core.errors import InvalidStateTransition
        with self.assertRaises(InvalidStateTransition):
            d.run(job.id)
        self.assertEqual(job.state, JobState.REJECTED)

    def test_business_check_in_tool_fails_job_with_field(self):
        d, _, files = make_env()
        file_id = files.put("a.txt", b"hello")
        job = d.execute("extract_text", {"fileId": file_id, "language": "RU!"})
        self.assertEqual(job.state, JobState.FAILED)
        self.assertEqual((job.error["code"], job.error["field"]), ("INVALID_INPUT", "language"))

    def test_tool_typed_errors_fail_job(self):
        d, _, files = make_env()
        cases = [
            ("extract_text", {"fileId": "nope"}, "FILE_NOT_FOUND"),
            ("extract_text", {"fileId": files.put("a.pdf", b"%PDF")}, "UNSUPPORTED_FORMAT"),
            ("calculate_statistics", {"textFileId": files.put("b.txt", b"\xff\xfe")},
             "INVALID_INPUT"),
            ("convert_format", {"fileId": files.put("c.txt", b"x"), "targetFormat": "exe"},
             "INVALID_INPUT"),
            ("convert_format", {"fileId": files.put("c.txt", b"x"), "targetFormat": "pdf"},
             "UNSUPPORTED_FORMAT"),
        ]
        for op, params, code in cases:
            with self.subTest(op=op, code=code):
                job = d.execute(op, params)
                self.assertEqual((job.state, job.error["code"]), (JobState.FAILED, code))

    def test_extract_text_at_deadline_fails_with_timeout(self):
        d, _, files = make_env(timeout_seconds=0, clock=lambda: 10.0)
        file_id = files.put("a.txt", b"hello")

        job = d.execute("extract_text", {"fileId": file_id})

        self.assertEqual((job.state, job.error["code"]), (JobState.FAILED, "TOOL_TIMEOUT"))

    def test_extract_text_at_file_size_boundary_accepts_only_within_limit(self):
        for size in (MAX_FILE_BYTES, MAX_FILE_BYTES + 1):
            with self.subTest(size=size):
                dispatcher, _, files = make_env()
                content = b"a" * size
                file_id = files.put("source.txt", content)

                job = dispatcher.execute("extract_text", {"fileId": file_id})

                if size == MAX_FILE_BYTES:
                    self.assertEqual(job.state, JobState.SUCCEEDED)
                    output_id = job.result["output_file_id"]
                    self.assertNotEqual(output_id, file_id)
                    self.assertEqual(files.get(output_id).content, content)
                else:
                    self.assertEqual(job.state, JobState.FAILED)
                    self.assertEqual((job.error["code"], job.error["field"]),
                                     ("INVALID_INPUT", "fileId"))
                    self.assertIsNone(job.result)

    def test_execute_when_tool_returns_wrong_type_fails_job(self):
        class WrongResultTool(CountingTool):
            def execute(self, input, context):
                return {"data": {}}

        registry = Registry()
        tool = WrongResultTool()
        registry.register(tool)
        dispatcher, _, _ = make_env(registry)

        with self.assertLogs("core.dispatcher", level="ERROR") as logs:
            job = dispatcher.execute(tool.name, {})

        self.assertEqual(job.state, JobState.FAILED)
        self.assertEqual(job.error, {"code": "TOOL_INTERNAL_ERROR", "message": "internal tool error"})
        self.assertIsNone(job.result)
        self.assertEqual(logs.records[0].event_fields["error_code"], "TOOL_INTERNAL_ERROR")

    def test_execute_when_tool_crashes_fails_job_without_internal_details(self):
        from core import build_default_registry
        reg = build_default_registry()
        reg.register(CrashingTool())
        d, _, _ = make_env(reg)

        with self.assertLogs("core.dispatcher", level="ERROR"):
            job = d.execute("crashing", {})

        self.assertEqual((job.state, job.error["code"]), (JobState.FAILED, "TOOL_INTERNAL_ERROR"))
        self.assertIsNone(job.result)
        self.assertNotIn("password", str(job.error))


if __name__ == "__main__":
    unittest.main()
