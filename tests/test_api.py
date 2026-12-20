from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from service.api import make_server
from service.contract import openapi
from service.storage import migrate, transaction


class HttpTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "jobs.sqlite3"
        self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self):
        self.server = make_server(self.database, port=0, **self.server_options())
        self.worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.worker.start()

    def server_options(self):
        return {}

    def stop_server(self):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()

    def request(self, method, path, body=None, headers=None):
        status, data, _ = self.request_with_headers(method, path, body, headers)
        return status, data

    def request_with_headers(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            if response.getheader("Content-Type") == "application/json":
                data = json.loads(data)
            return response.status, data, response.headers
        finally:
            connection.close()

    def upload(self):
        status, body = self.request("POST", "/files?name=sample.txt", b"Hello world.",
                                    {"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 201)
        return body["fileId"]

    def create(self, file_id, operation="extract_text", key="create-001", **fields):
        body = {"fileId": file_id, "operations": [operation], **fields}
        return self.request("POST", "/jobs", json.dumps(body),
                            {"Content-Type": "application/json", "Idempotency-Key": key})

    def assert_error(self, response, status, code, field=None):
        actual_status, body = response
        self.assertEqual(actual_status, status)
        self.assertEqual(set(body), {"code", "message", "details"})
        self.assertEqual(body["code"], code)
        self.assertIsInstance(body["message"], str)
        self.assertEqual(body["details"], {"field": field} if field else {})


class ApiTests(HttpTestCase):
    def test_create_state_and_download_result_after_restart(self):
        file_id = self.upload()
        status, job = self.create(file_id)
        self.assertEqual(status, 201)
        url = "/jobs/" + job["id"]
        self.assertEqual(self.request("GET", url), (200, job))
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["result"]["data"]["characters"], 12)
        self.stop_server()
        self.start_server()
        self.assertEqual(self.request("GET", url), (200, job))
        output = job["result"]["output_file_id"]
        self.assertEqual(self.request("GET", "/files/" + output), (200, b"Hello world."))
        self.assertEqual(self.create(file_id), (200, job))

    def test_core_and_http_errors_have_same_shape(self):
        file_id = self.upload()
        self.assert_error(self.create(file_id, "unknown"), 400, "UNKNOWN_OPERATION")
        self.assert_error(self.create(file_id, "convert_format"), 422, "INVALID_INPUT", "targetFormat")
        missing_id = uuid4().hex
        failed = self.create(missing_id, key="create-missing")
        self.assert_error(failed, 422, "FILE_NOT_FOUND", "fileId")
        self.assertEqual(self.create(missing_id, key="create-missing"), failed)
        self.assert_error(self.request("GET", "/jobs/" + str(uuid4())), 404, "JOB_NOT_FOUND")
        self.assert_error(self.request("GET", "/jobs?limit=0"), 400, "INVALID_INPUT", "limit")
        self.assert_error(self.request("GET", "/unknown"), 404, "NOT_FOUND")

    def test_status_is_controlled_by_job(self):
        file_id = self.upload()
        self.assert_error(self.create(file_id, status="succeeded"), 422, "INVALID_INPUT", "body")
        _, job = self.create(file_id)
        url = "/jobs/" + job["id"]
        self.assert_error(self.request("PATCH", url), 405, "METHOD_NOT_ALLOWED")
        self.assert_error(self.request("DELETE", url), 409, "OPERATION_NOT_SUPPORTED")
        self.assertEqual(self.request("GET", url), (200, job))

    def test_list_limit_and_pagination(self):
        file_id = self.upload()
        self.create(file_id)
        self.create(file_id, key="create-002")
        self.assert_error(self.request("GET", "/jobs?limit=1001"), 400, "INVALID_INPUT", "limit")
        status, page = self.request("GET", "/jobs?limit=1&offset=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual((page["limit"], page["offset"]), (1, 1))

    def test_invalid_job_parameters(self):
        file_id = self.upload()
        self.assert_error(self.create(file_id, "convert_format", outputFormat="csv"),
                          422, "INVALID_INPUT", "outputFormat")
        response = self.request("POST", "/jobs", json.dumps({"fileId": file_id, "operations": []}),
                                {"Content-Type": "application/json", "Idempotency-Key": "empty-001"})
        self.assert_error(response, 422, "INVALID_INPUT", "operations")

    def test_concurrent_replay_creates_one_job_and_one_output(self):
        file_id = self.upload()
        with ThreadPoolExecutor(max_workers=2) as executor:
            replies = list(executor.map(self.create, [file_id, file_id]))
        self.assertEqual(sorted(status for status, _ in replies), [200, 201])
        self.assertEqual(replies[0][1], replies[1][1])
        with transaction(self.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 2)
        self.assert_error(self.create(file_id, "calculate_statistics"), 409, "IDEMPOTENCY_KEY_REUSED")
        self.assert_error(self.create(file_id, "unknown"), 409, "IDEMPOTENCY_KEY_REUSED")

    def test_create_with_existing_key_returns_original_job_or_conflict(self):
        source_id = self.upload()
        other_id = self.upload()
        first_status, original = self.create(source_id)
        self.assertEqual(first_status, 201)

        replay = self.create(source_id)
        conflict = self.create(other_id)
        page = self.request("GET", "/jobs")

        self.assertEqual(replay, (200, original))
        self.assert_error(conflict, 409, "IDEMPOTENCY_KEY_REUSED")
        self.assertEqual(page, (200, {"items": [original], "limit": 20, "offset": 0}))

    def test_completion_write_failure_rolls_back_job_result_and_file(self):
        file_id = self.upload()
        with transaction(self.database, write=True) as db:
            db.execute("""CREATE TRIGGER fail_completion BEFORE UPDATE OF result ON jobs
                          BEGIN SELECT RAISE(ABORT, 'private SQL detail'); END""")
        with self.assertLogs("service.api", "ERROR"):
            failure = self.create(file_id)
        self.assert_error(failure, 500, "INTERNAL_ERROR")
        self.assertNotIn("private SQL detail", failure[1]["message"])
        with transaction(self.database, write=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 1)
            db.execute("DROP TRIGGER fail_completion")
        self.assertEqual(self.create(file_id)[0], 201)

    def test_tool_failure_hides_internal_details(self):
        file_id = self.upload()
        with patch("core.tools.ExtractTextTool.execute", side_effect=RuntimeError("private path")):
            with self.assertLogs("core.dispatcher", "ERROR"):
                response = self.create(file_id)
        self.assert_error(response, 500, "TOOL_INTERNAL_ERROR")
        self.assertNotIn("private path", response[1]["message"])

    def test_migrations_apply_to_empty_database(self):
        with transaction(self.database) as db:
            self.assertEqual([row[0] for row in db.execute("SELECT version FROM schema_migrations")], [1, 2])
            for table in ("files", "jobs"):
                self.assertIsNotNone(db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
                ).fetchone())


class ContractTests(unittest.TestCase):
    def test_committed_openapi_matches_routes_and_schemas(self):
        path = Path(__file__).resolve().parents[1] / "docs/api/openapi.yaml"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), openapi())


class MigrationTests(unittest.TestCase):
    def test_migrate_when_database_is_empty_creates_and_versions_schema(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "empty.sqlite3"
            with transaction(database) as db:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])

            migrate(database)
            migrate(database)

            with transaction(database) as db:
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )}
                versions = [row[0] for row in db.execute("SELECT version FROM schema_migrations")]
            self.assertTrue({"files", "jobs", "schema_migrations"}.issubset(tables))
            self.assertEqual(versions, [1, 2])
