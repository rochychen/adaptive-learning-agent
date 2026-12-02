CREATE TABLE IF NOT EXISTS chat_conversations (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id),
    title TEXT,
    document_id TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS chat_conversations_owner_updated
    ON chat_conversations (owner_id, updated_at DESC, id);

CREATE TABLE IF NOT EXISTS chat_turns (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL,
    question TEXT NOT NULL,
    reply TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'COMPLETED', 'INTERRUPTED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS chat_turns_history ON chat_turns (conversation_id, id DESC);
CREATE INDEX IF NOT EXISTS chat_turns_context ON chat_turns (conversation_id, document_id, id DESC)
    WHERE status = 'COMPLETED';
CREATE UNIQUE INDEX IF NOT EXISTS chat_turns_one_pending ON chat_turns (conversation_id)
    WHERE status = 'PENDING';
