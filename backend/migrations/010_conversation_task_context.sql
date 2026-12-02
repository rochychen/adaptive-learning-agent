CREATE TABLE IF NOT EXISTS conversation_tasks (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id),
    origin_conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('discussion', 'document')),
    topic TEXT NOT NULL CHECK (char_length(topic) BETWEEN 1 AND 80),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS conversation_tasks_owner_document_recent
    ON conversation_tasks (owner_id, document_id, updated_at DESC, id);

ALTER TABLE chat_conversations ADD COLUMN IF NOT EXISTS active_context_task_id TEXT
    REFERENCES conversation_tasks(id) ON DELETE SET NULL;
ALTER TABLE chat_turns ADD COLUMN IF NOT EXISTS context_task_id TEXT
    REFERENCES conversation_tasks(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS chat_conversations_active_context_task ON chat_conversations (active_context_task_id)
    WHERE active_context_task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS chat_turns_context_task ON chat_turns (context_task_id, id DESC)
    WHERE context_task_id IS NOT NULL;
