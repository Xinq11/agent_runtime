"""Thin core `PgOssStore` facade composing PostgreSQL + local file kernel repositories.

Zero RAG, Skills, or Ops coupling — extensions own their own schemas and repositories.
"""

from __future__ import annotations

from dataclasses import asdict
import os
from typing import Any, Dict, Optional, TYPE_CHECKING

from agent_runtime.framework.core.config import read_spans
from agent_runtime.framework.core.contracts import AuthScope
from agent_runtime.framework.core.storage import ObjectStoreProtocol, StorageProtocol
from agent_runtime.infra.files import LocalFileStore
from agent_runtime.infra.pg.approvals import PgApprovalsMixin
from agent_runtime.infra.pg.artifacts import PgArtifactsMixin
from agent_runtime.infra.pg.gc import PgGcMixin
from agent_runtime.infra.pg.sessions import PgSessionsMixin

DEFAULT_PG_DSN = "postgresql://agent:agent_demo@localhost:5432/agent_runtime"


class PgOssStore(
    PgSessionsMixin,
    PgApprovalsMixin,
    PgArtifactsMixin,
    PgGcMixin,
):
    """Unified core PostgreSQL + pluggable ObjectStore facade implementing `StorageProtocol`."""

    def __init__(self, dsn: Optional[str] = None, oss: Optional[ObjectStoreProtocol] = None):
        super().__init__(dsn or os.getenv("PG_DSN") or DEFAULT_PG_DSN)
        self.oss = oss or LocalFileStore()

    def check_health(self) -> None:
        self.rows("SELECT 1")
        self.oss.check_available()

    def get_thread_state_snapshot(
        self,
        scope: AuthScope,
        thread_id: str = "",
        trace_id: str = "",
    ) -> Dict[str, Any]:
        """Core execution state snapshot for a caller-owned thread/trace (ZERO RAG/Skills queries)."""
        resolved_tid = (thread_id or "").strip()
        clean_trace = (trace_id or "").strip()

        if clean_trace:
            trace_tid = self.resolve_trace_thread(scope, clean_trace)
            if resolved_tid and resolved_tid != trace_tid:
                raise LookupError("轨迹不存在")
            resolved_tid = trace_tid
        elif resolved_tid:
            self.own_thread(scope, resolved_tid)

        if not resolved_tid:
            return {
                "thread_id": "",
                "trace_id": None,
                "recent_traces": [],
                "spans": [],
                "summary": {"covered_up_to_msg_id": 0, "text": ""},
                "approvals": [],
                "workspace_files": [],
            }

        traces = self.rows(
            "SELECT trace_id FROM runtime_traces WHERE thread_id=%s ORDER BY created_at DESC LIMIT 20",
            (resolved_tid,),
        )
        recent = [r["trace_id"] for r in traces]
        target = clean_trace or next(iter(recent), None)
        summary, cursor = self.get_summary(resolved_tid)
        args = (scope.user_id, resolved_tid)
        approvals = self.rows(
            """SELECT review_id,thread_id,actor_id,run_id,op_key,tool_name,args_hash,
               summary,EXTRACT(EPOCH FROM expires_at)::float8 AS expires_at,decision,approver_id,reason,
               EXTRACT(EPOCH FROM consumed_at)::float8 AS consumed_at FROM tool_approvals
               WHERE actor_id=%s AND thread_id=%s
                 AND (decision <> 'pending' OR EXISTS (
                     SELECT 1 FROM agent_runs r WHERE r.run_id=tool_approvals.run_id
                       AND r.status='paused' AND (r.resume_review_id IS NULL OR r.resume_review_id=tool_approvals.review_id)
                 ))
               ORDER BY (decision='pending') DESC, expires_at DESC LIMIT 50""",
            args,
        )
        workspace_files = [f.public() for f in self.list_workspace_files(resolved_tid)]
        return {
            "thread_id": resolved_tid,
            "trace_id": target,
            "recent_traces": recent,
            "spans": [asdict(s) for s in read_spans(self, target) or ()] if target else [],
            "summary": {"covered_up_to_msg_id": cursor, "text": summary},
            "approvals": approvals,
            "workspace_files": workspace_files,
        }


if TYPE_CHECKING:
    _check_pg_store: StorageProtocol = PgOssStore()
    _check_local_oss: ObjectStoreProtocol = LocalFileStore()


__all__ = ["PgOssStore"]
