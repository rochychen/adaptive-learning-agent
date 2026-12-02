CREATE TABLE IF NOT EXISTS chat_quiz_context (
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL,
    draft JSONB,
    session_id TEXT REFERENCES sessions(id),
    PRIMARY KEY (conversation_id, document_id)
);
