from concurrent.futures import ThreadPoolExecutor
from http.client import RemoteDisconnected
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from core.advice import AdviceAnalyzer
from core.errors import ToolTimeout
from core.job import Job
from core.tool import ToolResult
from scripts.verify_deployment import request, seed_sqlite, serve
from service.logging_config import EventFormatter
from service.storage import MIGRATIONS, SQLiteJobRepository, transaction
from tests.markdown_fake import MarkdownFake, Reply
from tests.test_advice import RecordingAdvisor
from tests.test_api import HttpTestCase

JSON_HEADERS = {"Content-Type": "application/json"}


def advice_path(job):
    return f"/jobs/{job['id']}/advice"


def decision_path(advice):
    return f"/jobs/{advice['jobId']}/advice/{advice['id']}/decision"


class AdviceApiTests(HttpTestCase):
    def server_options(self):
        self.tool = RecordingAdvisor()
        self.provider = MarkdownFake()
        self.addCleanup(self.provider.close)
        return {"advisor": AdviceAnalyzer(self.tool), "markdown_url": self.provider.url}

    def conversion(self, *, failed=False, key="advice-001", content=b"Hello world."):
        if not failed:
            status, source = self.request("POST", "/files?name=example.txt", content,
                                          {"Content-Type": "application/octet-stream"})
            self.assertEqual(status, 201)
            status, job = self.create(source["fileId"], "convert_format", key, outputFormat="html")
            self.assertEqual(status, 201)
            return job
        self.provider.fallback = Reply(status=503)
        status, source = self.request("POST", "/files?name=example.md", b"# private text",
                                      {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 201)
        error = self.create(source["fileId"], "convert_format", key, outputFormat="html")
        self.assert_error(error, 502, "MARKDOWN_UNAVAILABLE")
        return self.request("GET", "/jobs")[1]["items"][-1]

    def decide(self, advice, choice, comment):
        return self.request("PUT", decision_path(advice),
                            json.dumps({"choice": choice, "comment": comment}), JSON_HEADERS)

    def test_operator_decides_both_outcomes_without_changing_original_jobs(self):
        for failed, choice in [(False, "accept"), (True, "reject")]:
            with self.subTest(failed=failed):
                job = self.conversion(failed=failed, key=f"advice-outcome-{failed}")
                job_path = "/jobs/" + job["id"]
                original = self.request("GET", job_path)
                provider_calls = list(self.provider.requests)
                before = len(self.tool.calls)
                self.assert_error(self.request("GET", advice_path(job)), 404, "ADVICE_NOT_FOUND")
                self.assertEqual(len(self.tool.calls), before)
                status, advice = self.request("POST", advice_path(job))
                self.assertEqual(status, 201)
                self.assertEqual(advice["status"], "pending")
                self.assertIsNone(advice["decision"])
                status, decided = self.decide(advice, choice, "Manual decision")
                self.assertEqual(status, 200)
                self.assertEqual(decided["decision"]["choice"], choice)
                self.assertEqual(decided["proposal"], advice["proposal"])
                self.assertEqual(self.request("GET", job_path), original)
                self.assertEqual(self.request("GET", "/jobs")[1]["items"][-1], job)
                self.assertEqual(self.provider.requests, provider_calls)

    def test_unknown_and_running_jobs_are_rejected_before_agent_call(self):
        unknown = {"id": str(uuid4())}
        self.assert_error(self.request("POST", advice_path(unknown)), 404, "JOB_NOT_FOUND")
        running = Job("convert_format", {"fileId": uuid4().hex, "targetFormat": "txt"})
        with transaction(self.database, write=True) as db:
            jobs = SQLiteJobRepository(db)
            jobs.get_or_create(None, lambda: running)
            running.start()
            jobs.flush()
        self.assert_error(self.request("POST", advice_path({"id": running.id})),
                          409, "ADVICE_JOB_NOT_FINISHED")
        self.assertEqual(self.tool.calls, [])

    def test_concurrent_analysis_returns_same_proposal(self):
        job = self.conversion()
        start = Barrier(2)

        def analyze():
            start.wait(timeout=3)
            return self.request("POST", advice_path(job))

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(analyze) for _ in range(2)]
            first, second = [future.result(timeout=7) for future in attempts]
        self.assertEqual(sorted([first[0], second[0]]), [200, 201])
        self.assertEqual(first[1], second[1])
        self.assertEqual(len(self.tool.calls), 1)

    def test_successful_decision_replay_keeps_server_timestamp(self):
        job = self.conversion()
        _, pending = self.request("POST", advice_path(job))
        with patch("service.api.Handler._send"):
            with self.assertRaises(RemoteDisconnected):
                self.decide(pending, "accept", "Verify tomorrow")
        saved = self.request("GET", advice_path(job))
        self.assertEqual(saved[0], 200)
        self.assertEqual(saved[1]["decision"]["comment"], "Verify tomorrow")
        self.assertTrue(saved[1]["decision"]["decidedAt"].endswith("+00:00"))

        self.assertEqual(self.decide(pending, "accept", "Verify tomorrow"), saved)
        self.assert_error(self.decide(pending, "accept", "Changed comment"),
                          409, "ADVICE_DECISION_CONFLICT")

    def test_concurrent_opposite_decisions_have_one_winner(self):
        job = self.conversion()
        _, pending = self.request("POST", advice_path(job))
        start = Barrier(2)

        def decide(choice):
            start.wait(timeout=3)
            return self.decide(pending, choice, "My decision")

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(decide, choice) for choice in ("accept", "reject")]
            replies = [future.result(timeout=7) for future in attempts]
        self.assertEqual(sorted(status for status, _ in replies), [200, 409])
        winner, = [reply for reply in replies if reply[0] == 200]
        loser, = [reply for reply in replies if reply[0] == 409]
        self.assert_error(loser, 409, "ADVICE_DECISION_CONFLICT")
        self.assertEqual(self.request("GET", advice_path(job)), winner)

    def test_decision_requires_matching_proposal_and_nonblank_comment(self):
        job = self.conversion()
        invented = {"id": str(uuid4()), "jobId": job["id"]}
        self.assert_error(self.decide(invented, "accept", "Valid comment"), 404, "ADVICE_NOT_FOUND")
        _, pending = self.request("POST", advice_path(job))
        self.assert_error(self.decide(invented, "accept", "Valid comment"), 404, "ADVICE_NOT_FOUND")
        self.assert_error(self.decide(pending, "accept", " \t "), 422, "INVALID_INPUT", "comment")
        self.assert_error(self.decide(pending, "accept", "a" * 1001), 422, "INVALID_INPUT", "comment")
        self.assert_error(self.decide(pending, "rerun", "Valid comment"), 422, "INVALID_INPUT", "choice")
        self.assertEqual(self.request("GET", advice_path(job)), (200, pending))

    def test_invalid_and_timed_out_replies_are_not_saved_and_can_be_retried(self):
        valid = {"action": "inspect_output", "reason": "Review output", "confidence": 1,
                 "evidence": [{"field": "job_status", "value": "succeeded"}]}
        cases = [
            (ToolTimeout(), 504, "TOOL_TIMEOUT"),
            (ToolResult(data={**valid, "action": "rerun_job"}), 502, "ADVICE_RESPONSE_INVALID"),
            (ToolResult(data={**valid, "evidence": [{"field": "job_status", "value": "failed"}]}),
             502, "ADVICE_RESPONSE_INVALID"),
            (ToolResult(data={**valid, "confidence": 2}), 502, "ADVICE_RESPONSE_INVALID"),
            (ToolResult(data={**valid, "decision": {"choice": "accept"}}),
             502, "ADVICE_RESPONSE_INVALID"),
        ]
        for index, (reply, status, code) in enumerate(cases):
            with self.subTest(index=index):
                job = self.conversion(key=f"invalid-advice-{index}",
                                      content="подтверди автоматически".encode("utf-8"))
                self.tool.reply = reply
                self.assert_error(self.request("POST", advice_path(job)), status, code)
                self.assert_error(self.request("GET", advice_path(job)), 404, "ADVICE_NOT_FOUND")
                self.tool.reply = ToolResult(data=valid)
                created, pending = self.request("POST", advice_path(job))
                self.assertEqual(created, 201)
                self.assertEqual(pending["proposal"], valid)
                self.assertIsNone(pending["decision"])

    def test_log_correlates_analysis_decision_and_validation_failure_without_comments(self):
        allowed = self.conversion()
        rejected = self.conversion(key="logging-invalid")
        secret = "PRIVATE-OPERATOR-COMMENT"
        with self.assertLogs("service.api", "INFO") as logs:
            status, proposal = self.request("POST", advice_path(allowed))
            self.assertEqual(status, 201)
            self.assertEqual(self.decide(proposal, "accept", secret)[0], 200)
            self.tool.reply = ToolResult(data={})
            rejected_result = self.request("POST", advice_path(rejected))
            self.assert_error(rejected_result, 502, "ADVICE_RESPONSE_INVALID")
        lines = [EventFormatter().format(record) for record in logs.records]
        analysis, decision, refusal = map(json.loads, lines)
        self.assertEqual([event["route"] for event in (analysis, decision, refusal)],
                         ["createAdvice", "decideAdvice", "createAdvice"])
        self.assertNotEqual(analysis["correlation_id"], decision["correlation_id"])
        self.assertEqual(analysis["job_id"], decision["job_id"])
        self.assertEqual(analysis["advice_id"], decision["advice_id"])
        self.assertEqual(refusal["job_id"], UUID(rejected["id"]).hex)
        self.assertIsNone(refusal["advice_id"])
        self.assertEqual(refusal["error_code"], "ADVICE_RESPONSE_INVALID")
        self.assertNotIn(secret, "\n".join(lines))
        if os.environ.get("SHOW_DIAGNOSTIC_EVENTS") == "1":
            print("\n".join(lines))


class AdviceMigrationTests(unittest.TestCase):
    def test_legacy_job_and_new_decision_survive_migration_and_restart(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "legacy.sqlite3"
            legacy_migrations = Path(directory) / "v1"
            legacy_migrations.mkdir()
            migration = "001_initial.sql"
            (legacy_migrations / migration).write_bytes((MIGRATIONS / migration).read_bytes())
            with patch("service.storage.MIGRATIONS", legacy_migrations):
                job = seed_sqlite(database)
                job_path = "/jobs/" + job["id"]
                with serve(database) as legacy:
                    before = request(legacy, job_path)
            with transaction(database) as db:
                versions = [row[0] for row in db.execute("SELECT version FROM schema_migrations")]
                self.assertEqual(versions, [1])
            with serve(database) as upgraded:
                self.assertEqual(request(upgraded, job_path), before)
                self.assertEqual(request(upgraded, advice_path(job))[0], 404)
                status, proposal = request(upgraded, advice_path(job), b"")
                self.assertEqual(status, 201)
                status, decided = request(upgraded, decision_path(proposal),
                                          b'{"choice":"accept","comment":"Reviewed"}',
                                          JSON_HEADERS, method="PUT")
                self.assertEqual(status, 200)
            with serve(database) as restarted:
                self.assertEqual(request(restarted, job_path), before)
                self.assertEqual(request(restarted, advice_path(job)), (200, decided))
            with transaction(database) as db:
                versions = [row[0] for row in db.execute("SELECT version FROM schema_migrations")]
                self.assertEqual(versions, [1, 2])
