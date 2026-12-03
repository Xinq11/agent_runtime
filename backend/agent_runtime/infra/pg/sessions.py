"""PostgreSQL repository mixin for threads, messages, traces, summaries, feedback, and thread state."""

from __future__ import annotations

from dataclasses import asdict
import json
from typing import Any, Dict, List, Optional, Tuple

from agent_runtime.framework.core.contracts.messages import AttachmentVersionUnavailable
from agent_runtime.framework.core.config import read_spans, uid
from agent_runtime.framework.core.contracts import AuthScope, Message, ToolCall


class PgSessionsMixin:
    """Thread metadata, message history, trace records, compaction summaries, and core state."""

    def own_thread(self, scope: AuthScope, tid: str) -> Dict[str, Any]:
        rows = self.rows(
            "SELECT * FROM agent_threads WHERE thread_id=%s AND actor_id=%s",
            (tid, scope.user_id),
        )
        if not rows:
            raise LookupError("对话不存在")
        return rows[0]

    def resolve_trace_thread(self, scope: AuthScope, trace_id: str) -> str:
        """Return the thread_id for `trace_id` iff the owning thread belongs to `scope.user_id`."""
        rows = self.rows(
            """SELECT rt.thread_id
               FROM runtime_traces rt
               JOIN agent_threads t ON t.thread_id = rt.thread_id
               WHERE rt.trace_id=%s AND t.actor_id=%s""",
            (trace_id, scope.user_id),
        )
        if not rows:
            raise LookupError("轨迹不存在")
        return str(rows[0]["thread_id"])

    def create_thread(self, scope: AuthScope, tid: str, title: str) -> Dict[str, Any]:
        with self.transaction() as cur:
            cur.execute(
                """INSERT INTO agent_threads(thread_id,actor_id,title)
                   VALUES (%s,%s,%s)
                   ON CONFLICT DO NOTHING""",
                (tid, scope.user_id, title),
            )
            if title != "新对话" and cur.rowcount == 0:
                cur.execute("""UPDATE agent_threads SET title=%s
                               WHERE thread_id=%s AND actor_id=%s AND title='新对话'""",
                            (title, tid, scope.user_id))
        return self.own_thread(scope, tid)

    def list_threads(self, scope: AuthScope, limit: int = 80) -> List[Dict[str, Any]]:
        return self.rows(
            """
            SELECT t.thread_id, t.title, t.created_at,
                   (SELECT count(*) FROM session_messages m WHERE m.thread_id=t.thread_id) AS message_count
            FROM agent_threads t
            WHERE t.actor_id=%s
              AND (EXISTS (SELECT 1 FROM session_messages m WHERE m.thread_id=t.thread_id)
                   OR EXISTS (SELECT 1 FROM workspace_files f WHERE f.thread_id=t.thread_id))
            ORDER BY t.created_at DESC
            LIMIT %s
            """,
            (scope.user_id, limit),
        )

    def latest_attachment_hashes(self, thread_id: str) -> Dict[str, str]:
        with self.transaction() as cur:
            cur.execute(
                """SELECT DISTINCT ON (pin.key) pin.key, pin.value
                   FROM session_messages m CROSS JOIN LATERAL
                        jsonb_each_text(m.metadata->'attachment_hashes') pin
                   WHERE m.thread_id=%s AND m.role='user'
                   ORDER BY pin.key, m.msg_id DESC""",
                (thread_id,),
            )
            return dict(cur.fetchall())

    def record_turn_start(self, thread_id: str, trace_id: str, user_text: str, attachment_hashes=None) -> None:
        metadata = {"trace_id": trace_id}
        requested = attachment_hashes or {}
        if any(not p.startswith("uploads/") for p in requested):
            raise AttachmentVersionUnavailable("附件必须来自此会话的 uploads 目录。")
        with self.transaction() as cur:
            if requested:
                # Pinning, draft collection, and overwrites must agree on the same revision.
                cur.execute("SELECT 1 FROM agent_threads WHERE thread_id=%s FOR UPDATE", (thread_id,))
                cur.execute(
                    """SELECT r.key FROM jsonb_each_text(%s::jsonb) r
                       WHERE NOT EXISTS (SELECT 1 FROM workspace_files f
                           WHERE f.thread_id=%s AND f.logical_path=r.key AND f.sha256=r.value)
                       AND NOT EXISTS (SELECT 1 FROM workspace_upload_versions v
                           WHERE v.thread_id=%s AND v.logical_path=r.key AND v.sha256=r.value)
                       LIMIT 1""", (json.dumps(requested), thread_id, thread_id),
                )
                if cur.fetchone():
                    raise AttachmentVersionUnavailable("所选附件版本已不可用，请重新上传后发送。")
                metadata["attachment_hashes"] = requested
                images = [{"path": p, "sha256": digest} for p, digest in requested.items()
                          if p.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
                if images:
                    metadata["visuals"] = images
            cur.execute("""UPDATE agent_threads SET title=%s
                           WHERE thread_id=%s AND title='新对话'""",
                        (user_text.strip()[:48] or "新对话", thread_id))
            # Serialize the first message with abort, even if the executor thread is still running.
            cur.execute("SELECT status, request_id FROM agent_runs WHERE thread_id=%s AND trace_id=%s FOR UPDATE",
                        (thread_id, trace_id))
            run = cur.fetchone()
            if run and run[0] != "running":
                raise ValueError("该运行已结束")
            if run:
                metadata["request_id"] = run[1]
            cur.execute("INSERT INTO runtime_traces(trace_id,thread_id) VALUES (%s,%s)", (trace_id, thread_id))
            cur.execute(
                "INSERT INTO session_messages(thread_id,role,content,metadata) VALUES (%s,'user',%s,%s::jsonb)",
                (thread_id, user_text, json.dumps(metadata)),
            )

    def save_turn_messages(
        self,
        thread_id: str,
        trace_id: str,
        messages: List[Message],
        *,
        step_key: str,
    ) -> None:
        if not messages:
            return
        with self.transaction() as cur:
            cur.execute("SELECT status FROM agent_runs WHERE thread_id=%s AND trace_id=%s FOR UPDATE",
                        (thread_id, trace_id))
            run = cur.fetchone()
            if run and run[0] != "running":
                # An abort can commit before the worker flushes already finished siblings.
                if run[0] == "cancelled":
                    for m in messages:
                        if m.role == "tool":
                            cur.execute(
                                """UPDATE session_messages SET content=%s, metadata=%s::jsonb
                                   WHERE thread_id=%s AND role='tool' AND tool_call_id=%s
                                     AND metadata->>'trace_id'=%s AND metadata->>'cancelled'='true'
                                     AND metadata->>'step_key'=%s""",
                                (m.content, json.dumps({**m.metadata, "trace_id": trace_id, "step_key": step_key}),
                                 thread_id, m.tool_call_id, trace_id, step_key),
                            )
                return
            cur.execute(
                """SELECT 1 FROM session_messages
                   WHERE thread_id=%s AND metadata->>'trace_id'=%s AND metadata->>'step_key'=%s LIMIT 1""",
                (thread_id, trace_id, step_key),
            )
            if cur.fetchone():
                return
            for m in messages:
                meta = {**m.metadata, "trace_id": trace_id, "step_key": step_key}
                cur.execute(
                    """INSERT INTO session_messages(thread_id,role,content,tool_calls,tool_call_id,name,metadata)
                       VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s::jsonb)""",
                    (
                        thread_id,
                        m.role,
                        m.content,
                        json.dumps([asdict(t) for t in m.tool_calls]),
                        m.tool_call_id,
                        m.name,
                        json.dumps(meta),
                    ),
                )

    def list_messages(self, thread_id: str, after_msg_id: int = 0) -> List[Message]:
        return self._read_messages(thread_id, after_msg_id, "metadata")

    def list_turn_messages(self, thread_id: str, trace_id: str) -> List[Message]:
        return self._read_messages(thread_id, 0, "metadata", trace_id)

    def list_context_messages(self, thread_id: str, after_msg_id: int = 0) -> List[Message]:
        """Read messages and their durable cancellation state in one database snapshot."""
        metadata_sql = """(metadata - 'user_aborted_run') || CASE WHEN metadata->>'trace_id' IN (
            SELECT trace_id FROM agent_runs WHERE thread_id=%(thread)s
            AND status='cancelled' AND cancel_requested_at IS NOT NULL
        ) THEN '{"user_aborted_run":true}'::jsonb ELSE '{}'::jsonb END"""
        return self._read_messages(thread_id, after_msg_id, metadata_sql)

    def _read_messages(self, thread_id: str, after_msg_id: int, metadata_sql: str,
                       trace_id: Optional[str] = None) -> List[Message]:
        turn_filter = "AND metadata->>'trace_id'=%(trace)s" if trace_id is not None else ""
        with self.transaction() as cur:
            cur.execute(
                f"""SELECT role,content,tool_calls,tool_call_id,name,msg_id,{metadata_sql}
                    FROM session_messages WHERE thread_id=%(thread)s AND msg_id>%(after)s
                    {turn_filter} ORDER BY msg_id""",
                {"thread": thread_id, "after": after_msg_id, "trace": trace_id},
            )
            return [
                Message(role, body, [ToolCall(**c) for c in calls], cid, name, mid, meta)
                for role, body, calls, cid, name, mid, meta in cur.fetchall()
            ]

    def get_summary(self, thread_id: str) -> Tuple[str, int]:
        with self.transaction() as cur:
            cur.execute(
                "SELECT summary_text,covered_up_to_msg_id FROM session_summaries WHERE thread_id=%s",
                (thread_id,),
            )
            return cur.fetchone() or ("", 0)

    def save_summary(self, thread_id: str, summary_text: str, covered_up_to_msg_id: int) -> None:
        self.save_summary_if_current(thread_id, summary_text, covered_up_to_msg_id, expected_cursor=None)

    def save_summary_if_current(
        self, thread_id: str, summary_text: str, covered_up_to_msg_id: int, *, expected_cursor: Optional[int]
    ) -> None:
        with self.transaction() as cur:
            # Reject stale workers, including after thread deletion/recreation.
            cur.execute("SELECT 1 FROM agent_threads WHERE thread_id=%s FOR UPDATE", (thread_id,))
            if not cur.fetchone():
                return
            cur.execute(
                """INSERT INTO session_summaries (thread_id,summary_text,covered_up_to_msg_id)
                   SELECT %s,%s,%s WHERE EXISTS (
                       SELECT 1 FROM session_messages WHERE thread_id=%s AND msg_id=%s)
                   AND (%s::bigint IS NULL OR COALESCE((
                       SELECT covered_up_to_msg_id FROM session_summaries WHERE thread_id=%s),0)=%s)
                   ON CONFLICT (thread_id) DO UPDATE
                   SET summary_text=EXCLUDED.summary_text, covered_up_to_msg_id=EXCLUDED.covered_up_to_msg_id
                   WHERE session_summaries.covered_up_to_msg_id <= EXCLUDED.covered_up_to_msg_id""",
                (
                    thread_id,
                    summary_text,
                    covered_up_to_msg_id,
                    thread_id,
                    covered_up_to_msg_id,
                    expected_cursor,
                    thread_id,
                    expected_cursor,
                ),
            )

    def delete_thread(self, scope: AuthScope, thread_id: str) -> bool:
        """Delete a thread and all dependent messages, traces, spans, runs, approvals, and artifacts."""
        oss_keys: set[str] = set()
        with self.transaction() as cur:
            cur.execute(
                "SELECT 1 FROM agent_threads WHERE thread_id=%s AND actor_id=%s FOR UPDATE",
                (thread_id, scope.user_id),
            )
            if not cur.fetchone():
                return False

            cur.execute("SELECT oss_key FROM tool_outputs WHERE thread_id=%s", (thread_id,))
            oss_keys.update(r[0] for r in cur.fetchall() if r[0])

            cur.execute(
                """SELECT oss_key, extracted_oss_key FROM workspace_files WHERE thread_id=%s
                   UNION ALL SELECT oss_key, extracted_oss_key FROM workspace_upload_versions WHERE thread_id=%s""",
                (thread_id, thread_id),
            )
            oss_keys.update(k for row in cur.fetchall() for k in row if k)

            cur.execute(
                "DELETE FROM agent_spans WHERE trace_id IN (SELECT trace_id FROM runtime_traces WHERE thread_id=%s)",
                (thread_id,),
            )
            cur.execute("DELETE FROM tool_outputs WHERE thread_id=%s", (thread_id,))
            cur.execute("DELETE FROM tool_approvals WHERE thread_id=%s", (thread_id,))
            cur.execute("DELETE FROM agent_runs WHERE thread_id=%s", (thread_id,))
            cur.execute("DELETE FROM workspace_files WHERE thread_id=%s", (thread_id,))
            cur.execute("DELETE FROM message_feedback WHERE thread_id=%s", (thread_id,))
            cur.execute("DELETE FROM runtime_traces WHERE thread_id=%s", (thread_id,))
            cur.execute("DELETE FROM session_summaries WHERE thread_id=%s", (thread_id,))
            cur.execute("DELETE FROM session_messages WHERE thread_id=%s", (thread_id,))
            cur.execute(
                "DELETE FROM agent_threads WHERE thread_id=%s AND actor_id=%s",
                (thread_id, scope.user_id),
            )

        oss = getattr(self, "oss", None)
        if oss is not None and hasattr(oss, "delete_object"):
            for k in oss_keys:
                oss.delete_object(k)
        return True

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
        workspace_files = [asdict(f) for f in self.list_workspace_files(resolved_tid)]
        return {
            "thread_id": resolved_tid,
            "trace_id": target,
            "recent_traces": recent,
            "spans": [asdict(s) for s in read_spans(self, target) or ()] if target else [],
            "summary": {"covered_up_to_msg_id": cursor, "text": summary},
            "approvals": approvals,
            "workspace_files": workspace_files,
        }

    def save_message_feedback(
        self,
        scope: AuthScope,
        *,
        thread_id: str,
        trace_id: str,
        rating: str = "down",
        reason: str = "",
        msg_id: Optional[int] = None,
        answer_excerpt: str = "",
    ) -> Dict[str, Any]:
        """Persist or update a user's feedback on an assistant reply."""
        self.own_thread(scope, thread_id)
        clean_reason = (reason or "").strip()[:500]
        clean_excerpt = (answer_excerpt or "").strip()[:400]
        with self.transaction() as cur:
            resolved_msg_id = msg_id
            if resolved_msg_id is None:
                cur.execute(
                    """SELECT msg_id, content FROM session_messages
                       WHERE thread_id=%s AND role='assistant' AND metadata->>'trace_id'=%s
                       ORDER BY msg_id DESC LIMIT 1""",
                    (thread_id, trace_id),
                )
                row = cur.fetchone()
                if row:
                    resolved_msg_id = row[0]
                    if not clean_excerpt and row[1]:
                        clean_excerpt = str(row[1]).strip()[:400]
            else:
                cur.execute(
                    "SELECT msg_id, content FROM session_messages WHERE thread_id=%s AND msg_id=%s",
                    (thread_id, resolved_msg_id),
                )
                row = cur.fetchone()
                if not row:
                    resolved_msg_id = None
                elif not clean_excerpt and row[1]:
                    clean_excerpt = str(row[1]).strip()[:400]

            fid = uid("fb")
            cur.execute(
                """INSERT INTO message_feedback
                   (feedback_id, thread_id, actor_id, trace_id, msg_id, rating, reason, answer_excerpt)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (thread_id, actor_id, trace_id) DO UPDATE
                   SET rating=EXCLUDED.rating,
                       reason=EXCLUDED.reason,
                       msg_id=COALESCE(EXCLUDED.msg_id, message_feedback.msg_id),
                       answer_excerpt=CASE
                           WHEN EXCLUDED.answer_excerpt <> '' THEN EXCLUDED.answer_excerpt
                           ELSE message_feedback.answer_excerpt
                       END,
                       updated_at=now()
                   RETURNING feedback_id, thread_id, actor_id, trace_id, msg_id,
                             rating, reason, answer_excerpt, created_at, updated_at""",
                (
                    fid,
                    thread_id,
                    scope.user_id,
                    trace_id,
                    resolved_msg_id,
                    rating,
                    clean_reason,
                    clean_excerpt,
                ),
            )
            cols = [d.name for d in cur.description]
            return dict(zip(cols, cur.fetchone()))

    def delete_message_feedback(self, scope: AuthScope, *, thread_id: str, trace_id: str) -> bool:
        """Remove a user's feedback on a specific assistant reply."""
        self.own_thread(scope, thread_id)
        with self.transaction() as cur:
            cur.execute(
                """DELETE FROM message_feedback
                   WHERE thread_id=%s AND actor_id=%s AND trace_id=%s""",
                (thread_id, scope.user_id, trace_id),
            )
            return cur.rowcount > 0

    def list_thread_feedback(self, scope: AuthScope, thread_id: str) -> List[Dict[str, Any]]:
        """List all persisted feedback entries for the caller in this thread."""
        self.own_thread(scope, thread_id)
        return self.rows(
            """SELECT feedback_id, thread_id, trace_id, msg_id, rating, reason,
                      answer_excerpt, created_at, updated_at
               FROM message_feedback
               WHERE thread_id=%s AND actor_id=%s
               ORDER BY created_at DESC""",
            (thread_id, scope.user_id),
        )
