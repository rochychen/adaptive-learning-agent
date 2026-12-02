CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id),
    title TEXT NOT NULL,
    format TEXT NOT NULL CHECK (format IN ('txt', 'md', 'pdf')),
    content BYTEA NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('UPLOADED', 'PROCESSING', 'READY', 'FAILED')),
    created_at DOUBLE PRECISION NOT NULL,
    run_count INTEGER NOT NULL DEFAULT 0,
    claim_token TEXT,
    lease_until DOUBLE PRECISION,
    question_set TEXT,
    error_code TEXT,
    error_message TEXT,
    CHECK ((status = 'PROCESSING') = (claim_token IS NOT NULL AND lease_until IS NOT NULL)),
    CHECK ((status = 'READY') = (question_set IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS documents_owner_recent ON documents (owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS documents_ingest_queue ON documents (status, created_at, lease_until)
    WHERE status IN ('UPLOADED', 'PROCESSING');

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS document_id TEXT NOT NULL DEFAULT 'fixture-python-basics';
