"""SQLite adapters implementing the storage protocols from core.storage."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from core.errors import JobNotFound
from core.job import Job, JobState
from core.storage import FileNotInStorage, StoredFile

MIGRATIONS = Path(__file__).with_name("migrations")


@contextmanager
def transaction(database, *, write=False):
    db = sqlite3.connect(database)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
    finally:
        db.close()


def migrate(database):
    with transaction(database, write=True) as db:
        initialized = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
        ).fetchone()
        versions = set()
        if initialized:
            versions = {row[0] for row in db.execute("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            version = int(path.stem.split("_", 1)[0])
            if version in versions:
                continue
            statement = ""
            for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if statement.strip():
                raise ValueError(f"incomplete migration {path.name}")
            db.execute("INSERT INTO schema_migrations VALUES (?)", (version,))


class SQLiteDatabase:
    def __init__(self, path):
        self.path = path

    def transaction(self, *, write=False):
        return transaction(self.path, write=write)

    def migrate(self):
        migrate(self.path)

    def ready(self):
        uri = Path(self.path).resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("SELECT id FROM jobs LIMIT 0")
                db.execute("SELECT id FROM files LIMIT 0")
        except sqlite3.Error:
            return False
        return True


class SQLiteFileStorage:
    def __init__(self, db):
        self.db = db

    def put(self, name, content):
        file_id = uuid.uuid4().hex
        self.db.execute("INSERT INTO files VALUES (?, ?, ?)", (file_id, name, bytes(content)))
        return file_id

    def get(self, file_id):
        row = self.db.execute("SELECT name, content FROM files WHERE id = ?", (file_id,)).fetchone()
        if row is None:
            raise FileNotInStorage(file_id)
        return StoredFile(row["name"], row["content"])


def now():
    return datetime.now(timezone.utc).isoformat()


class SQLiteJobRepository:
    """Keeps one Job instance per ID within a transaction."""

    def __init__(self, db):
        self.db = db
        self.loaded = {}

    def _load(self, row):
        job_id = row["id"]
        if job_id in self.loaded:
            return self.loaded[job_id][0]
        job = Job(row["operation"], json.loads(row["params"]), row["idempotency_key"], job_id)
        history = json.loads(row["history"])
        for _, target in history[1:]:
            job.transition_to(JobState(target), result=json.loads(row["result"]),
                              error=json.loads(row["error"]))
        self.loaded[job_id] = job, len(history)
        return job

    def get(self, job_id):
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFound("Job not found")
        return self._load(row)

    def by_key(self, key):
        row = self.db.execute("SELECT * FROM jobs WHERE idempotency_key = ?", (key,)).fetchone()
        return self._load(row) if row is not None else None

    def get_or_create(self, key, factory):
        existing = self.by_key(key)
        if existing is not None:
            return existing, False
        job = factory()
        timestamp = now()
        self.db.execute(
            """INSERT INTO jobs
               (id, operation, params, idempotency_key, state, result, error, history,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job.id, job.operation, json.dumps(job.params), key, job.state.value,
             "null", "null", json.dumps(job.history), timestamp, timestamp),
        )
        self.loaded[job.id] = job, len(job.history)
        return job, True

    def list_all(self):
        return [self._load(row) for row in self.db.execute("SELECT * FROM jobs ORDER BY rowid")]

    def page(self, limit, offset):
        rows = self.db.execute("SELECT * FROM jobs ORDER BY rowid LIMIT ? OFFSET ?", (limit, offset))
        return [self._load(row) for row in rows]

    def timestamps(self, job_id):
        row = self.db.execute(
            "SELECT created_at, updated_at FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return row["created_at"], row["updated_at"]

    def flush(self):
        for job, initial_history_length in self.loaded.values():
            if len(job.history) == initial_history_length:
                continue
            self.db.execute(
                "UPDATE jobs SET state = ?, result = ?, error = ?, history = ?, updated_at = ? "
                "WHERE id = ?",
                (job.state.value, json.dumps(job.result), json.dumps(job.error),
                 json.dumps(job.history), now(), job.id),
            )
            self.loaded[job.id] = job, len(job.history)
