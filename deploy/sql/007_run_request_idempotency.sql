BEGIN;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS request_hash text;
-- Older releases allowed duplicate keys. Keep historical rows intact.
CREATE UNIQUE INDEX IF NOT EXISTS agent_runs_fingerprinted_request
    ON agent_runs (thread_id, request_id) WHERE request_hash IS NOT NULL;
COMMIT;
