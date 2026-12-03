-- Upgrades run after the old backend has drained its active and paused runs.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM agent_runs
        WHERE actor_scope IS NULL AND status IN ('running', 'paused')
    ) THEN
        RAISE EXCEPTION 'Drain or cancel active legacy runs before upgrading Agent Runtime';
    END IF;
END
$$;

DROP TABLE IF EXISTS tool_runs;
ALTER TABLE agent_runs DROP COLUMN IF EXISTS request_hash;
