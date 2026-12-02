ALTER TABLE documents ADD COLUMN IF NOT EXISTS job_kind TEXT NOT NULL DEFAULT 'quiz'
    CHECK (job_kind IN ('analysis', 'quiz'));
ALTER TABLE documents ADD COLUMN IF NOT EXISTS analysis TEXT;
ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_status_check;
ALTER TABLE documents ADD CONSTRAINT documents_status_check
    CHECK (status IN ('UPLOADED', 'PROCESSING', 'ANALYZED', 'READY', 'FAILED'));