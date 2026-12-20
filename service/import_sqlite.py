"""Import a consistent SQLite snapshot into an empty PostgreSQL database."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from .postgres import PostgresDatabase

TABLES = {
    "files": ("id", "name", "content"),
    "jobs": ("id", "operation", "params", "idempotency_key", "state", "result",
             "error", "history", "created_at", "updated_at"),
}


def import_sqlite(source, target):
    uri = Path(source).resolve().as_uri() + "?mode=ro"
    target.migrate()
    counts = {}
    with closing(sqlite3.connect(uri, uri=True)) as old, target.transaction(write=True) as new:
        old.execute("BEGIN")
        if any(new.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in TABLES):
            raise ValueError("The target database must be empty")
        for table, columns in TABLES.items():
            fields = ", ".join(columns)
            parameters = ", ".join("?" for _ in columns)
            rows = old.execute(f"SELECT {fields} FROM {table} ORDER BY rowid")
            count = 0
            for row in rows:
                new.execute(f"INSERT INTO {table} ({fields}) VALUES ({parameters})", row)
                count += 1
            counts[table] = count
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Path to the old SQLite database")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("Set DATABASE_URL or pass --database-url")
    try:
        counts = import_sqlite(args.source, PostgresDatabase(args.database_url))
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    print(f"Imported {counts['jobs']} Job(s) and {counts['files']} file(s)")


if __name__ == "__main__":
    main()
