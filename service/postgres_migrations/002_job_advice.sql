CREATE TABLE job_advice (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id),
    proposal TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE advice_decisions (
    advice_id TEXT PRIMARY KEY REFERENCES job_advice(id),
    choice TEXT NOT NULL CHECK (choice IN ('accept', 'reject')),
    comment TEXT NOT NULL CHECK (length(trim(comment)) BETWEEN 1 AND 1000),
    decided_at TEXT NOT NULL
);
