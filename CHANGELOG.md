# Changelog

All notable changes to `agent-runtime` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased] — 2.0.0

### Breaking change
- PostgreSQL is now optional. Hosts using the default store must install `agent-runtime[postgres]` or `agent-runtime[postgres,server]`. The Docker image includes both extras. Hosts with a custom store can pass it to `AgentRuntimeApp` or `create_app` without PostgreSQL.

### Changed
- HTTP/SSE 1.1 keeps the `/api/v1` routes and adds step numbers, `step_saved` with tool identities, and the `skipped` tool status.
- An explicit write failure or a rejected approval skips later writes in that batch. Reads can continue. Clarification defers writes for a new model decision.
- Model observers receive isolated snapshots of the prepared request. Their time is recorded before inference.

### Fixed
- The workbench preserves step order, tool receipts and pending approvals across stream recovery. It distinguishes calls waiting for receipts from calls known to be running.

## [1.0.0] - 2026-12-07

First production-ready release of **Agent Runtime** — a lean, storage-pluggable Python Agent Harness SDK + HTTP/SSE v1 server + reference React workbench.

### Highlights
- **Native Async Execution Kernel (`AgentTurnExecutor`)**: Zero heavy orchestration framework dependency (no LangChain/LangGraph/Redis/Celery); single-active-run PostgreSQL lock, per-run token budget guardrail (`AGENT_MAX_TOKENS_PER_RUN`), and upstream LLM retry + circuit breaker.
- **High-Risk Approval & Structured Clarification (`ask_user`)**: Unified `paused` state machine and durable `tool_approvals` handoff across disconnects and restarts. Clarification pauses strictly before any pending write executes and lets the model re-decide using the user's answer.
- **Bounded Context Management**: Soft/hard token-window budgeting, zero-cost tool-output micro-compaction, large output disk spill with pagination (`read_tool_output`), and concurrency-/queue-bounded background summarization (`SessionCompactor`).
- **Workspace Files, Quotas & Reliable Lifecycle GC**: Multi-version workspace attachments & generated reports with `read(query=...)` full-text search, `write(old_text/new_text)` partial edit, PDF vision page reading, per-user/global storage quotas (serialized via PG advisory locks), disk low-water protection, configurable TTL (`AGENT_FILE_TTL_DAYS=30`), active-run protection, and unified durable blob deletion (`pending_blob_deletions` + atomic `.orphan_blobs/` local spool fallback).
- **Strict Tool Typing & Plugin Architecture**: `@tool` supports `Literal` / `Enum` and raises `TypeError` on unsupported parameter types; `ToolSpec.parameters_schema` is the single validation source of truth. Customer extensions plug in via `AgentPlugin`, `SubAgentProfile`, `AgentMiddleware`, `SkillProvider`, `RagProvider`, `IdentityResolver`, and `AccessController`.
- **Pluggable Storage Contract (`StorageProtocol` & `ObjectStoreProtocol`)**: Swap only the blob backend (S3 / Aliyun OSS / MinIO via 7-method `ObjectStoreProtocol`) or replace the entire persistence layer (`StorageProtocol`), backed by `mypy` static typing and reusable `agent_runtime.testing` contract suites.
- **Deployment & Observability**: Docker Compose stack with container log rotation, structured JSON logs + PostgreSQL trace/span waterfall, and an optional Prometheus/Loki/Grafana example overlay (`examples/enterprise_expense`).

### Artifacts
- **Backend Docker Image**: `ghcr.io/xinq11/agent-runtime-backend:1.0.0`
- **Frontend Docker Image**: `ghcr.io/xinq11/agent-runtime-frontend:1.0.0`
- **Python SDK Wheel**: `agent_runtime-1.0.0-py3-none-any.whl` (attached to GitHub Release)

### Important Defaults & Operational Notes
- **Database**: Requires PostgreSQL 16 (default `PgOssStore` auto-bootstraps idempotent core tables).
- **Default File TTL**: `AGENT_FILE_TTL_DAYS` defaults to `30` days (set `0` to disable expiry); active `running`/`paused` threads are always protected from expiry and GC.
- **Default Quotas**: `AGENT_MAX_USER_STORAGE_BYTES=200 MiB`, `AGENT_MAX_TOTAL_STORAGE_BYTES=2 GiB`, `AGENT_MIN_FREE_DISK_BYTES=100 MiB`.
- **Multi-Replica Deployments**: The default `LocalFileStore` targets single-node volumes; for multi-replica deployments, pass a shared `ObjectStoreProtocol` (S3/OSS/MinIO) to `PgOssStore(oss=...)`.
- **Pure SDK Mode**: When embedding `AgentRuntimeApp` without the built-in FastAPI server, schedule `store.reclaim_expired_data()` periodically from your host process.
