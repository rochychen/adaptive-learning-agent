CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS login_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    expires_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS goals (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    topic_id TEXT NOT NULL,
    timezone TEXT NOT NULL,
    UNIQUE (user_id, topic_id)
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES goals(id),
    status TEXT NOT NULL CHECK (status IN (
        'AWAITING_ANSWER', 'SCORING', 'COMPLETED', 'SCORING_FAILED', 'CANCELLED'
    )),
    question_set TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS sessions_one_active_per_goal
    ON sessions (goal_id)
    WHERE status IN ('AWAITING_ANSWER', 'SCORING', 'SCORING_FAILED');
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
    idempotency_key TEXT NOT NULL,
    answer_hash TEXT NOT NULL,
    answers TEXT NOT NULL,
    result TEXT,
    error_code TEXT
);
CREATE TABLE IF NOT EXISTS scoring_jobs (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    state TEXT NOT NULL CHECK (state IN ('QUEUED', 'RUNNING', 'DONE', 'FAILED', 'CANCELLED')),
    run_count INTEGER NOT NULL DEFAULT 0,
    available_at DOUBLE PRECISION NOT NULL,
    lease_until DOUBLE PRECISION,
    claim_token TEXT,
    CHECK (
        (state = 'RUNNING' AND lease_until IS NOT NULL AND claim_token IS NOT NULL)
        OR (state <> 'RUNNING' AND lease_until IS NULL AND claim_token IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS scoring_jobs_ready ON scoring_jobs (state, available_at, lease_until);
CREATE TABLE IF NOT EXISTS mastery (
    goal_id TEXT PRIMARY KEY REFERENCES goals(id),
    score_units INTEGER NOT NULL CHECK (score_units BETWEEN 0 AND 100000000),
    evidence_count INTEGER NOT NULL CHECK (evidence_count >= 0)
);
CREATE TABLE IF NOT EXISTS mastery_evidence (
    goal_id TEXT NOT NULL REFERENCES mastery(goal_id),
    question_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES attempts(id),
    PRIMARY KEY (goal_id, question_id)
);
CREATE TABLE IF NOT EXISTS review_tasks (
    goal_id TEXT PRIMARY KEY REFERENCES goals(id),
    due_at DOUBLE PRECISION NOT NULL
);
