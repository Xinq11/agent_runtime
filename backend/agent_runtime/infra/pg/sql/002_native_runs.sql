ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS actor_scope jsonb;
ALTER TABLE tool_approvals DROP COLUMN IF EXISTS policy_rev;
