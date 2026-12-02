CREATE TABLE IF NOT EXISTS learning_task_progress (
    task_id TEXT NOT NULL REFERENCES conversation_tasks(id) ON DELETE CASCADE,
    fact_key TEXT NOT NULL,
    value TEXT CHECK (value IS NULL OR char_length(value) BETWEEN 1 AND 160),
    source_turn_id BIGINT NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, fact_key)
);

CREATE INDEX IF NOT EXISTS learning_task_progress_source ON learning_task_progress (source_turn_id);
CREATE INDEX IF NOT EXISTS learning_task_progress_current
    ON learning_task_progress (task_id, source_turn_id DESC) WHERE value IS NOT NULL;
