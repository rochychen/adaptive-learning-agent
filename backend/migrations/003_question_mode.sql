ALTER TABLE documents
    ADD COLUMN IF NOT EXISTS generation_mode TEXT CHECK (generation_mode IN ('rules', 'llm')),
    ADD COLUMN IF NOT EXISTS model_name TEXT;

UPDATE documents SET generation_mode = 'rules' WHERE status = 'READY' AND generation_mode IS NULL;
