ALTER TABLE sessions
    ADD COLUMN IF NOT EXISTS generation_spec JSONB,
    ADD COLUMN IF NOT EXISTS generation_claim_token TEXT,
    ADD COLUMN IF NOT EXISTS generation_lease_until DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS generation_run_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS generation_error TEXT;

ALTER TABLE sessions DROP CONSTRAINT IF EXISTS sessions_status_check;
ALTER TABLE sessions ADD CONSTRAINT sessions_status_check CHECK (status IN (
    'GENERATING', 'GENERATION_FAILED', 'AWAITING_ANSWER', 'SCORING', 'COMPLETED', 'SCORING_FAILED', 'CANCELLED'
));

CREATE UNIQUE INDEX IF NOT EXISTS sessions_one_open_per_goal ON sessions (goal_id)
    WHERE status IN ('GENERATING', 'AWAITING_ANSWER', 'SCORING', 'SCORING_FAILED');
DROP INDEX IF EXISTS sessions_one_active_per_goal;

CREATE INDEX IF NOT EXISTS sessions_generation_queue ON sessions (created_at, id)
    WHERE status = 'GENERATING';
