ALTER TABLE review_tasks
    ADD COLUMN IF NOT EXISTS id TEXT,
    ADD COLUMN IF NOT EXISTS document_id TEXT NOT NULL DEFAULT 'fixture-python-basics',
    ADD COLUMN IF NOT EXISTS anchor_question_id TEXT,
    ADD COLUMN IF NOT EXISTS anchor_question TEXT,
    ADD COLUMN IF NOT EXISTS stage INTEGER NOT NULL DEFAULT 0 CHECK (stage BETWEEN 0 AND 2),
    ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'SCHEDULED'
        CHECK (status IN ('SCHEDULED', 'QUEUED', 'PROCESSING', 'READY', 'FAILED', 'COMPLETED')),
    ADD COLUMN IF NOT EXISTS review_question TEXT,
    ADD COLUMN IF NOT EXISTS error_message TEXT,
    ADD COLUMN IF NOT EXISTS claim_token TEXT,
    ADD COLUMN IF NOT EXISTS lease_until DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS run_count INTEGER NOT NULL DEFAULT 0;

-- Earlier releases stored one undifferentiated reminder for the fixed source.
WITH legacy AS (
    SELECT old.goal_id, missed.item
    FROM review_tasks old
    LEFT JOIN LATERAL (
        SELECT question.value AS item
        FROM sessions s JOIN attempts a ON a.session_id = s.id
        CROSS JOIN LATERAL jsonb_array_elements(s.question_set::jsonb) AS question(value)
        CROSS JOIN LATERAL jsonb_array_elements(a.result::jsonb -> 'items') AS grade(value)
        WHERE s.goal_id = old.goal_id AND s.document_id = 'fixture-python-basics'
          AND grade.value ->> 'correct' = 'false'
          AND grade.value ->> 'question_id' = question.value ->> 'id'
        ORDER BY s.created_at DESC, s.id, question.value ->> 'id'
        LIMIT 1
    ) missed ON true
    WHERE old.id IS NULL
)
UPDATE review_tasks r SET
    id = 'legacy-' || r.goal_id,
    anchor_question_id = COALESCE(legacy.item ->> 'id', 'legacy-fixed'),
    anchor_question = legacy.item::text
FROM legacy WHERE legacy.goal_id = r.goal_id;

ALTER TABLE review_tasks ALTER COLUMN anchor_question_id SET NOT NULL;

DO $$
BEGIN
    IF EXISTS (
        SELECT FROM pg_constraint WHERE conrelid = 'review_tasks'::regclass
            AND contype = 'p' AND pg_get_constraintdef(oid) = 'PRIMARY KEY (goal_id)'
    ) THEN
        ALTER TABLE review_tasks DROP CONSTRAINT review_tasks_pkey;
        ALTER TABLE review_tasks ADD PRIMARY KEY (id);
        ALTER TABLE review_tasks ADD UNIQUE (goal_id, document_id, anchor_question_id);
    END IF;
END $$;

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS review_task_id TEXT REFERENCES review_tasks(id);
CREATE INDEX IF NOT EXISTS review_tasks_goal_due ON review_tasks (goal_id, due_at)
    WHERE status <> 'COMPLETED';
CREATE INDEX IF NOT EXISTS review_tasks_generation ON review_tasks (status, due_at, lease_until)
    WHERE status IN ('QUEUED', 'PROCESSING');
