-- One durable resume intent per running graph; completed approvals retain their own receipt.
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS resume_review_id text;
ALTER TABLE tool_approvals ADD COLUMN IF NOT EXISTS resume_receipt jsonb;
CREATE INDEX IF NOT EXISTS agent_runs_pending_resume ON agent_runs(resume_review_id)
    WHERE status='running' AND resume_review_id IS NOT NULL;
