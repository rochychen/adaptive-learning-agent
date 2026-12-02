ALTER TABLE sessions ADD COLUMN IF NOT EXISTS difficulty TEXT NOT NULL DEFAULT 'foundation'
    CHECK (difficulty IN ('foundation', 'intermediate', 'challenge'));
ALTER TABLE documents ADD COLUMN IF NOT EXISTS generation_difficulty TEXT NOT NULL DEFAULT 'foundation'
    CHECK (generation_difficulty IN ('foundation', 'intermediate', 'challenge'));

-- The prior schema's mastery records belong to the fixed Python source.
ALTER TABLE mastery ADD COLUMN IF NOT EXISTS document_id TEXT NOT NULL DEFAULT 'fixture-python-basics';
ALTER TABLE mastery ADD COLUMN IF NOT EXISTS difficulty TEXT NOT NULL DEFAULT 'foundation'
    CHECK (difficulty IN ('foundation', 'intermediate', 'challenge'));
ALTER TABLE mastery_evidence ADD COLUMN IF NOT EXISTS document_id TEXT NOT NULL DEFAULT 'fixture-python-basics';
ALTER TABLE mastery_evidence ADD COLUMN IF NOT EXISTS difficulty TEXT NOT NULL DEFAULT 'foundation'
    CHECK (difficulty IN ('foundation', 'intermediate', 'challenge'));

DO $$
BEGIN
    IF EXISTS (
        SELECT FROM pg_constraint WHERE conrelid = 'mastery'::regclass
            AND contype = 'p' AND cardinality(conkey) = 1
    ) THEN
        ALTER TABLE mastery_evidence DROP CONSTRAINT mastery_evidence_goal_id_fkey;
        ALTER TABLE mastery_evidence DROP CONSTRAINT mastery_evidence_pkey;
        ALTER TABLE mastery DROP CONSTRAINT mastery_pkey;
        ALTER TABLE mastery ADD PRIMARY KEY (goal_id, document_id);
        ALTER TABLE mastery_evidence ADD PRIMARY KEY (goal_id, document_id, question_id);
        ALTER TABLE mastery_evidence ADD FOREIGN KEY (goal_id, document_id)
            REFERENCES mastery (goal_id, document_id);
    END IF;
END $$;
