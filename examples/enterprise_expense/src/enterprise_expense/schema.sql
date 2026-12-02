CREATE TABLE IF NOT EXISTS oa_approvals (
    approval_id text PRIMARY KEY,
    thread_id text NOT NULL REFERENCES agent_threads ON DELETE CASCADE,
    applicant text NOT NULL,
    op_key text NOT NULL UNIQUE,
    title text NOT NULL,
    region text NOT NULL,
    amount numeric NOT NULL CHECK (amount >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('oa_approvals')
          AND conname = 'oa_approvals_thread_id_fkey' AND confdeltype <> 'c'
    ) THEN
        ALTER TABLE oa_approvals DROP CONSTRAINT oa_approvals_thread_id_fkey,
            ADD CONSTRAINT oa_approvals_thread_id_fkey FOREIGN KEY (thread_id)
            REFERENCES agent_threads ON DELETE CASCADE;
    END IF;
END $$;
