CREATE TABLE files (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    content BYTEA NOT NULL
);

CREATE TABLE jobs (
    sequence BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    params TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    state TEXT NOT NULL,
    result TEXT,
    error TEXT,
    history TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
