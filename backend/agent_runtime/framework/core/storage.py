"""Pluggable storage contracts (`StorageProtocol` & `ObjectStoreProtocol`) for `agent_runtime`.

Customer deployments may either:
  1. Keep the default PostgreSQL metadata layer (`PgOssStore`) and swap only the blob backend
     by passing a custom `ObjectStoreProtocol` (e.g., S3, Aliyun OSS, MinIO, GCS).
  2. Replace the entire persistence layer by implementing `StorageProtocol` (composed of 5
     domain sub-protocols) and verifying conformance with `agent_runtime.testing.StorageContractTestMixin`.

Concurrency, transaction, and idempotency invariants are documented on each protocol below.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

from agent_runtime.framework.core.contracts import (
    ApprovalDecision,
    ApprovalTicket,
    AuthScope,
    ExecutionContext,
    Message,
    RunRecord,
    SpanRecord,
    ToolOutputBlob,
    WorkspaceFileRecord,
)


@runtime_checkable
class ObjectStoreProtocol(Protocol):
    """Pluggable atomic blob store (local filesystem, S3, Aliyun OSS, MinIO, GCS).

    Implementations MUST guarantee:
      - `put_bytes` / `put_text` are atomic (readers never observe partial writes).
      - `delete_object` is idempotent (deleting a missing key succeeds silently).
      - `check_disk_space` raises `StorageQuotaExceeded(code="disk_low_water", status_code=507)`
        when local storage falls below configured low-water protection (no-op for cloud object stores).
    """

    def check_available(self) -> None: ...

    def check_disk_space(self, incoming_bytes: int = 0) -> None: ...

    def put_bytes(self, key: str, data: bytes) -> None: ...

    def put_text(self, key: str, text: str) -> None: ...

    def get_bytes(self, key: str) -> bytes: ...

    def get_text(self, key: str) -> str: ...

    def delete_object(self, key: str) -> None: ...


@runtime_checkable
class SessionStorageProtocol(Protocol):
    """Thread ownership, durable turn messages, incremental summaries, feedback & traces.

    Invariants:
      - `own_thread` MUST raise `LookupError` when the thread does not exist or belongs to another `actor_id`.
      - `create_thread` MUST be idempotent for the same `(actor_id, tid)` and raise `LookupError`
        on cross-owner collision.
      - Preserve user_text for display and return model_text (even if empty) in list_context_messages
        for both inference and summarization. has_user_message must survive trace reclamation.
      - `save_turn_messages` with `step_key` MUST be idempotent (duplicate `(thread_id, trace_id, step_key)`
        MUST NOT duplicate persisted messages).
      - `save_summary_if_current` MUST perform atomic CAS on `expected_cursor`, returning `False`
        without overwriting when another worker already advanced the cursor.
      - `delete_thread` MUST delete dependent metadata atomically and persist any failed blob
        deletions for retry so disk blobs are never leaked.
    """

    def own_thread(self, scope: AuthScope, tid: str) -> Dict[str, Any]: ...

    def resolve_trace_thread(self, scope: AuthScope, trace_id: str) -> str: ...

    def create_thread(self, scope: AuthScope, tid: str, title: str) -> Dict[str, Any]: ...

    def list_threads(self, scope: AuthScope, limit: int = 80) -> List[Dict[str, Any]]: ...

    def delete_thread(self, scope: AuthScope, thread_id: str) -> bool: ...

    def latest_attachment_hashes(self, thread_id: str) -> Dict[str, str]: ...

    def record_turn_start(
        self,
        thread_id: str,
        trace_id: str,
        user_text: str,
        attachment_hashes: Optional[Dict[str, str]] = None,
        *,
        model_text: Optional[str] = None,
    ) -> None: ...

    def has_user_message(self, thread_id: str, trace_id: str) -> bool: ...

    def save_turn_messages(
        self,
        thread_id: str,
        trace_id: str,
        messages: Sequence[Message],
        *,
        step_key: str,
    ) -> None: ...

    def list_messages(self, thread_id: str, after_msg_id: int = 0) -> List[Message]: ...

    def list_turn_messages(self, thread_id: str, trace_id: str) -> List[Message]: ...

    def list_context_messages(self, thread_id: str, after_msg_id: int = 0) -> List[Message]: ...

    def get_summary(self, thread_id: str) -> Tuple[str, int]: ...

    def save_summary_if_current(
        self,
        thread_id: str,
        summary_text: str,
        covered_up_to_msg_id: int,
        *,
        expected_cursor: int,
    ) -> bool: ...

    def save_span(self, span: SpanRecord) -> None: ...

    def list_spans(self, trace_id: str) -> List[SpanRecord]: ...

    def get_thread_state_snapshot(
        self,
        scope: AuthScope,
        thread_id: str = "",
        trace_id: str = "",
    ) -> Dict[str, Any]: ...

    def save_message_feedback(
        self,
        scope: AuthScope,
        *,
        thread_id: str,
        trace_id: str,
        rating: str,
        reason: str = "",
        msg_id: Optional[int] = None,
        answer_excerpt: str = "",
    ) -> Dict[str, Any]: ...

    def delete_message_feedback(self, scope: AuthScope, *, thread_id: str, trace_id: str) -> bool: ...

    def list_thread_feedback(self, scope: AuthScope, thread_id: str) -> List[Dict[str, Any]]: ...


@runtime_checkable
class RunStorageProtocol(Protocol):
    """Durable execution run lifecycle with single-active-run concurrency control.

    Invariants:
      - `create_run` MUST atomically enforce at most ONE active (`running` or `paused`) run per
        `thread_id`, returning `(False, reason)` (non-empty reason string) on active-run conflict,
        and raising `LookupError` when the thread does not exist or belongs to another `actor_id`.
      - `transition_run_status` MUST perform atomic CAS against `expected` (tuple of allowed current statuses).
      - `mark_run_cancelled` MUST be idempotent and only cancel active runs (`running`/`paused`).
      - `record_write_dispatch` MUST verify the run is still `running` before external write side effects.
    """

    def create_run(self, rec: RunRecord, *, scope: Optional[AuthScope] = None) -> Tuple[bool, Optional[str]]: ...

    def get_run(self, run_id: str) -> Optional[RunRecord]: ...

    def find_request_run_id(self, actor_id: str, thread_id: str, request_id: str) -> Optional[str]: ...

    def get_active_run(self, thread_id: str) -> Optional[RunRecord]: ...

    def mark_run_cancelled(self, run_id: str) -> Optional[RunRecord]: ...

    def transition_run_status(
        self,
        run_id: str,
        *,
        expected: Tuple[str, ...],
        new_status: str,
        review_id: Optional[str] = None,
        error_detail: Optional[str] = None,
    ) -> Optional[RunRecord]: ...

    def heartbeat_run(self, run_id: str) -> bool: ...

    def reap_stale_runs(
        self,
        stale_after_sec: float = 120.0,
        *,
        thread_id: Optional[str] = None,
        error_detail: str = "stale_run_recovered",
    ) -> int: ...

    def record_write_dispatch(self, ctx: ExecutionContext, call_id: str, op_key: str) -> bool: ...


@runtime_checkable
class ApprovalStorageProtocol(Protocol):
    """High-risk approval & clarification pause/resume state machine.

    Invariants:
      - `get_or_create_approval` MUST be idempotent per `(thread_id, actor_id, op_key, tool_name, args_hash, run_id)`.
      - `begin_approval_resume` MUST durably record an immutable decision while the run is `paused`,
        raising `ApprovalExpiredError` if expired and `RunStateError` if already decided differently.
      - `acquire_approval_execution` MUST grant execution to AT MOST ONE worker (atomic CAS `paused -> running`),
        raising `RunStateError` on contention so approvals never double-execute across restarts/workers.
      - `consume_approval` MUST enforce single consumption (`consumed_at IS NULL`) and reject expired/rejected tickets.
    """

    def get_or_create_approval(
        self,
        ctx: ExecutionContext,
        op_key: str,
        tool_name: str,
        args_hash: str,
        summary: Dict[str, Any],
        ttl_sec: Optional[int] = None,
    ) -> ApprovalTicket: ...

    def get_approval_ticket(self, review_id: str) -> Optional[ApprovalTicket]: ...

    def begin_approval_resume(self, run_id: str, decision: ApprovalDecision) -> None: ...

    def list_unclaimed_approval_decisions(self) -> List[ApprovalTicket]: ...

    def acquire_approval_execution(self, run_id: str, review_id: str) -> Tuple[Dict[str, Any], str, str]: ...

    def finish_approval_resume(
        self,
        run_id: str,
        review_id: str,
        status: str,
        next_review_id: Optional[str],
    ) -> Optional[RunRecord]: ...

    def consume_approval(self, ticket: ApprovalTicket, ctx: ExecutionContext) -> Optional[str]: ...


@runtime_checkable
class ArtifactStorageProtocol(Protocol):
    """Versioned workspace files and spilled tool outputs.

    Invariants:
      - `write_workspace_binary` / `write_workspace_file` MUST enforce per-thread count, per-user quota,
        global quota (serialized across threads so concurrent writes cannot bypass limits), and low-disk
        protection (`StorageQuotaExceeded`), and MUST NOT double-count overwritten bytes.
      - An expected_sha256 must match the current revision under the write lock. Raise
        WorkspaceVersionConflict on mismatch or disappearance before changing any version.
      - `read_workspace_file` / `read_workspace_bytes` MUST protect in-flight reads (including historical
        `sha256` versions) against concurrent GC deletion via shared locks, and MUST return
        `err="file_expired"` for expired files on idle threads while allowing reads on active (`running`/`paused`) threads.
      - `read_tool_output_page` MUST enforce `resource_owner` isolation and reject invalid pagination (`invalid_page`).
    """

    def save_tool_output(
        self,
        ctx: ExecutionContext,
        tool_name: str,
        full_text: str,
        preview: str,
        ttl_sec: Optional[int] = None,
    ) -> ToolOutputBlob: ...

    def read_tool_output_page(
        self,
        ctx: ExecutionContext,
        ref_id: str,
        offset: int = 0,
        limit: int = 4000,
    ) -> Tuple[Optional[str], Optional[str]]: ...

    def write_workspace_file(
        self,
        thread_id: str,
        logical_path: str,
        content: str,
        *,
        actor_id: str,
        content_type: str = "text/plain; charset=utf-8",
        run_id: Optional[str] = None,
        ttl_sec: Optional[int] = None,
        expected_sha256: Optional[str] = None,
    ) -> WorkspaceFileRecord: ...

    def write_workspace_binary(
        self,
        thread_id: str,
        logical_path: str,
        raw_bytes: bytes,
        *,
        extracted_text: str,
        is_binary: bool,
        actor_id: str,
        content_type: str = "application/octet-stream",
        max_files_per_thread: int = 50,
        expected_thread_created_at: Optional[datetime] = None,
        run_id: Optional[str] = None,
        ttl_sec: Optional[int] = None,
        expected_sha256: Optional[str] = None,
    ) -> WorkspaceFileRecord: ...

    def read_workspace_file(
        self,
        thread_id: str,
        logical_path: str,
        *,
        sha256: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[WorkspaceFileRecord], Optional[str]]: ...

    def read_workspace_bytes(
        self,
        thread_id: str,
        logical_path: str,
        *,
        sha256: Optional[str] = None,
    ) -> Tuple[Optional[bytes], Optional[WorkspaceFileRecord], Optional[str]]: ...

    def workspace_pdf_page_count(self, record: WorkspaceFileRecord) -> int: ...

    def list_workspace_files(self, thread_id: str) -> List[WorkspaceFileRecord]: ...

    def delete_workspace_file(
        self,
        thread_id: str,
        logical_path: str,
        *,
        draft_sha256: Optional[str] = None,
    ) -> None: ...


@runtime_checkable
class ReclamationStorageProtocol(Protocol):
    """Bounded periodic data reclamation and retryable blob cleanup.

    Invariants:
      - `reclaim_expired_data` MUST operate in bounded batches (`batch_size`), NEVER reclaim files
        belonging to threads with active `running`/`paused` runs, and persist failed physical blob
        deletions for backoff retry without starving healthy items.
    """

    def reclaim_expired_data(
        self,
        *,
        batch_size: int = 100,
        trace_ttl_days: Optional[int] = None,
        run_ttl_days: Optional[int] = None,
    ) -> Dict[str, int]: ...


@runtime_checkable
class StorageProtocol(
    SessionStorageProtocol,
    RunStorageProtocol,
    ApprovalStorageProtocol,
    ArtifactStorageProtocol,
    ReclamationStorageProtocol,
    Protocol,
):
    """Complete persistence contract required by `AgentRuntimeApp` and the HTTP/SSE API."""

    def bootstrap(self) -> None: ...

    def check_health(self) -> None: ...


__all__ = [
    "ApprovalStorageProtocol",
    "ArtifactStorageProtocol",
    "ObjectStoreProtocol",
    "ReclamationStorageProtocol",
    "RunStorageProtocol",
    "SessionStorageProtocol",
    "StorageProtocol",
]
