-- Core Agent Runtime PostgreSQL baseline schema (ZERO pgvector / RAG / Skills / demo dependency).

CREATE TABLE IF NOT EXISTS agent_threads (
    thread_id text PRIMARY KEY,
    actor_id text NOT NULL,
    title text NOT NULL DEFAULT '新对话',
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (actor_id, thread_id)
);

CREATE TABLE IF NOT EXISTS session_messages (
    msg_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    thread_id text NOT NULL REFERENCES agent_threads ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    content text NOT NULL DEFAULT '',
    tool_calls jsonb NOT NULL DEFAULT '[]',
    tool_call_id text,
    name text,
    metadata jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS session_messages_thread_cursor
    ON session_messages (thread_id, msg_id);

CREATE TABLE IF NOT EXISTS session_summaries (
    thread_id text PRIMARY KEY REFERENCES agent_threads ON DELETE CASCADE,
    summary_text text NOT NULL,
    covered_up_to_msg_id bigint NOT NULL CHECK (covered_up_to_msg_id >= 0)
);

CREATE TABLE IF NOT EXISTS runtime_traces (
    trace_id text PRIMARY KEY,
    thread_id text NOT NULL REFERENCES agent_threads ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS runtime_traces_by_thread
    ON runtime_traces (thread_id, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_runs (
    run_id text PRIMARY KEY,
    thread_id text NOT NULL REFERENCES agent_threads ON DELETE CASCADE,
    actor_id text NOT NULL,
    trace_id text NOT NULL,
    request_id text NOT NULL,
    actor_scope jsonb,
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'paused', 'completed', 'cancelled', 'failed')),
    resume_review_id text,
    cancel_requested_at timestamptz,
    error_detail text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS actor_scope jsonb;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS resume_review_id text;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS model_name text NOT NULL DEFAULT '';
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS depth integer NOT NULL DEFAULT 0,
                       ADD COLUMN IF NOT EXISTS max_depth integer NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS agent_runs_request_lookup
    ON agent_runs (actor_id, thread_id, request_id, created_at DESC, run_id DESC);
CREATE INDEX IF NOT EXISTS agent_runs_by_thread
    ON agent_runs (thread_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS agent_runs_active_per_thread
    ON agent_runs (thread_id) WHERE status IN ('running', 'paused');
CREATE INDEX IF NOT EXISTS agent_runs_pending_resume
    ON agent_runs (resume_review_id) WHERE status = 'running' AND resume_review_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS tool_approvals (
    review_id text PRIMARY KEY,
    thread_id text NOT NULL,
    actor_id text NOT NULL,
    run_id text NOT NULL DEFAULT '',
    op_key text NOT NULL,
    tool_name text NOT NULL,
    args_hash text NOT NULL,
    summary jsonb NOT NULL,
    expires_at timestamptz NOT NULL,
    decision text NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending', 'approved', 'rejected')),
    approver_id text,
    consumed_at timestamptz,
    FOREIGN KEY (actor_id, thread_id)
        REFERENCES agent_threads (actor_id, thread_id) ON DELETE CASCADE,
    CHECK ((decision = 'pending') = (approver_id IS NULL)),
    CHECK (consumed_at IS NULL OR decision = 'approved')
);
ALTER TABLE tool_approvals ADD COLUMN IF NOT EXISTS reason text NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS tool_approvals_op
    ON tool_approvals (op_key);

CREATE TABLE IF NOT EXISTS tool_outputs (
    ref_id text PRIMARY KEY,
    resource_owner text NOT NULL,
    tool_name text NOT NULL,
    preview text NOT NULL,
    total_chars integer NOT NULL CHECK (total_chars >= 0),
    expires_at timestamptz NOT NULL,
    oss_key text,
    thread_id text REFERENCES agent_threads ON DELETE CASCADE
);
ALTER TABLE tool_outputs ADD COLUMN IF NOT EXISTS thread_id text REFERENCES agent_threads ON DELETE CASCADE;
ALTER TABLE tool_outputs DROP CONSTRAINT IF EXISTS tool_outputs_resource_owner_ref_id_key CASCADE;
CREATE INDEX IF NOT EXISTS tool_outputs_expiry
    ON tool_outputs (expires_at);

CREATE TABLE IF NOT EXISTS workspace_files (
    thread_id text NOT NULL REFERENCES agent_threads ON DELETE CASCADE,
    logical_path text NOT NULL,
    version integer NOT NULL DEFAULT 1,
    oss_key text NOT NULL,
    sha256 text NOT NULL,
    size_bytes integer NOT NULL DEFAULT 0,
    content_type text NOT NULL DEFAULT 'text/plain; charset=utf-8',
    updated_by text NOT NULL,
    extracted_oss_key text,
    extracted_chars integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    PRIMARY KEY (thread_id, logical_path)
);
ALTER TABLE workspace_files ADD COLUMN IF NOT EXISTS expires_at timestamptz;
CREATE INDEX IF NOT EXISTS workspace_files_expiry
    ON workspace_files (expires_at)
    WHERE expires_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS workspace_files_owner
    ON workspace_files (updated_by);

CREATE TABLE IF NOT EXISTS workspace_upload_versions (
    LIKE workspace_files,
    PRIMARY KEY (thread_id, logical_path, sha256),
    FOREIGN KEY (thread_id, logical_path)
        REFERENCES workspace_files(thread_id, logical_path) ON DELETE CASCADE
);
ALTER TABLE workspace_upload_versions ADD COLUMN IF NOT EXISTS expires_at timestamptz;
CREATE INDEX IF NOT EXISTS workspace_upload_versions_expiry
    ON workspace_upload_versions (expires_at)
    WHERE expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS pending_blob_deletions (
    oss_key text PRIMARY KEY,
    attempts integer NOT NULL DEFAULT 0,
    last_error text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    next_retry_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pending_blob_deletions_retry
    ON pending_blob_deletions (next_retry_at);

CREATE TABLE IF NOT EXISTS message_feedback (
    feedback_id text PRIMARY KEY,
    thread_id text NOT NULL REFERENCES agent_threads(thread_id) ON DELETE CASCADE,
    actor_id text NOT NULL,
    trace_id text NOT NULL,
    msg_id bigint REFERENCES session_messages(msg_id) ON DELETE SET NULL,
    rating text NOT NULL CHECK (rating IN ('up', 'down')),
    reason text NOT NULL DEFAULT '',
    answer_excerpt text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (thread_id, actor_id, trace_id)
);
CREATE INDEX IF NOT EXISTS message_feedback_by_created_at
    ON message_feedback (created_at DESC);
CREATE INDEX IF NOT EXISTS message_feedback_by_thread
    ON message_feedback (thread_id, trace_id);

CREATE TABLE IF NOT EXISTS agent_spans (
    trace_id text NOT NULL,
    span_id text NOT NULL,
    parent_span_id text,
    service_name text NOT NULL,
    operation_name text NOT NULL,
    start_ms bigint NOT NULL,
    duration_ms bigint NOT NULL CHECK (duration_ms >= 0),
    status text NOT NULL DEFAULT 'ok',
    attributes jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (trace_id, span_id)
);
CREATE INDEX IF NOT EXISTS agent_spans_waterfall
    ON agent_spans (trace_id, start_ms);
