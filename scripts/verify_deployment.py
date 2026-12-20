"""Verify a fresh Compose deployment, database recovery, and a SQLite import."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from service.api import make_server


def request(base, path, body=None, headers=None, *, method=None):
    try:
        response = urlopen(Request(base + path, data=body, headers=headers or {}, method=method), timeout=5)
    except HTTPError as error:
        response = error
    with response:
        data = response.read()
        if response.headers.get_content_type() == "application/json":
            data = json.loads(data)
        return response.status, data


def expect(actual, expected):
    if actual != expected:
        raise RuntimeError(f"Expected {expected!r}, got {actual!r}")


@contextmanager
def serve(database):
    with make_server(database, port=0) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def seed_sqlite(path):
    with serve(path) as old:
        status, source = request(old, "/files?name=demo.txt", b"Migration demo",
                                 {"Content-Type": "application/octet-stream"})
        expect(status, 201)
        status, job = request(old, "/jobs", json.dumps({
            "fileId": source["fileId"], "operations": ["convert_format"], "outputFormat": "txt",
        }).encode(), {"Content-Type": "application/json", "Idempotency-Key": "migration-demo"})
        expect(status, 201)
        expect(job["status"], "succeeded")
        return job


def check_import(base, job):
    expect(request(base, "/jobs/" + job["id"]), (200, job))
    expect(request(base, "/files/" + job["fileId"]), (200, b"Migration demo"))
    output = job["result"]["output_file_id"]
    expect(request(base, "/files/" + output), (200, b"Migration demo"))
    print(f"Imported Job {job['id']}: HTTP 200, original and result files verified", flush=True)


def wait_ready(base):
    deadline = monotonic() + 40
    while monotonic() < deadline:
        try:
            if request(base, "/health/ready") == (200, {"status": "ready"}):
                return
        except (URLError, ConnectionError, TimeoutError):
            pass
        sleep(0.5)
    raise RuntimeError("The application did not become ready")


def main():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    project = "p7-check-" + uuid4().hex[:12]
    env = {**os.environ, "APP_PORT": str(port)}
    base = f"http://127.0.0.1:{port}"

    def compose(*args, capture=False, check=True):
        return subprocess.run(["docker", "compose", "-p", project, *args], env=env,
                              check=check, text=True, stdout=subprocess.PIPE if capture else None,
                              timeout=300)

    def app_start():
        identifier = compose("ps", "-q", "app", capture=True).stdout.strip()
        return subprocess.check_output(
            ["docker", "inspect", "-f", "{{.Id}} {{.State.StartedAt}}", identifier],
            text=True, timeout=10,
        ).strip()

    try:
        compose("up", "--build", "--wait", "--wait-timeout", "90")
        wait_ready(base)
        before = app_start()
        print("Before outage: readiness 200, liveness 200", flush=True)
        expect(request(base, "/health/live"), (200, {"status": "alive"}))
        compose("stop", "db")
        status, failure = request(base, "/health/ready")
        expect((status, failure["code"]), (503, "DATABASE_UNAVAILABLE"))
        expect(request(base, "/health/live"), (200, {"status": "alive"}))
        print("During outage: readiness 503, liveness 200", flush=True)
        compose("start", "db")
        wait_ready(base)
        expect(app_start(), before)
        print("After restart of database: readiness 200, application start time unchanged", flush=True)

        with TemporaryDirectory() as directory:
            source = Path(directory) / "legacy.sqlite3"
            job = seed_sqlite(source)
            compose("cp", str(source), "app:/tmp/legacy.sqlite3")
            compose("exec", "-T", "app", "python", "-m", "service.import_sqlite", "/tmp/legacy.sqlite3")
            check_import(base, job)
            advice_path = f"/jobs/{job['id']}/advice"
            expect(request(base, advice_path)[0], 404)
            status, advice = request(base, advice_path, b"")
            expect(status, 201)
            payload = b'{"choice":"accept","comment":"Verify result"}'
            decision_path = advice_path + f"/{advice['id']}/decision"
            headers = {"Content-Type": "application/json"}
            status, decided = request(base, decision_path, payload, headers, method="PUT")
            expect(status, 200)
            expect(request(base, decision_path, payload, headers, method="PUT"), (200, decided))
            compose("restart", "app")
            wait_ready(base)
            expect(request(base, advice_path), (200, decided))
            check_import(base, job)
            print("PostgreSQL advice and decision survive an application restart", flush=True)
    finally:
        compose("down", "--volumes", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
