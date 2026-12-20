"""PostgreSQL connection and migrations for the shared SQL repositories."""
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

MIGRATIONS = Path(__file__).with_name("postgres_migrations")
WRITE_LOCK = 781743219


class PostgresConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, parameters=()):
        # Repository SQL uses positional parameters and SQLite's insertion order.
        statement = query.replace("ORDER BY rowid", "ORDER BY sequence").replace("?", "%s")
        return self.connection.execute(statement, parameters)


class PostgresDatabase:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextmanager
    def transaction(self, *, write=False):
        with psycopg.connect(self.dsn, connect_timeout=2, row_factory=dict_row) as connection:
            if write:
                # Preserve SQLite's single-writer semantics for Job and idempotency updates.
                connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK,))
            else:
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield PostgresConnection(connection)

    def migrate(self):
        with self.transaction(write=True) as db:
            connection = db.connection
            connection.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version integer PRIMARY KEY)")
            applied = {row["version"] for row in connection.execute("SELECT version FROM schema_migrations")}
            for path in sorted(MIGRATIONS.glob("*.sql")):
                version = int(path.name.split("_", 1)[0])
                if version not in applied:
                    connection.execute(path.read_text(encoding="utf-8"), prepare=False)
                    connection.execute("INSERT INTO schema_migrations VALUES (%s)", (version,))

    def ready(self):
        try:
            with self.transaction() as db:
                db.execute("SET LOCAL statement_timeout = '1s'")
                db.execute("SELECT id FROM jobs LIMIT 0")
                db.execute("SELECT id FROM files LIMIT 0")
        except psycopg.Error:
            return False
        return True
