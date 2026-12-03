"""PostgreSQL repository mixin for durable `agent_runs` lifecycle and Abort transitions."""

from __future__ import annotations

from dataclasses import asdict
import json
from typing import Optional, Tuple

from agent_runtime.framework.core.contracts import RunRecord


class PgRunsMixin:
    """Short-transaction durable run state machine replacing long-lived advisory locks."""

    _RUN_COLS = """run_id,thread_id,actor_id,trace_id,request_id,status,
                   extract(epoch from cancel_requested_at)::float8,error_detail,model_name,depth,max_depth"""

    def record_write_dispatch(self, ctx, call_id, op_key):
        """Serialize external dispatch with abort so recovery can identify an unconfirmed write."""
        with self.transaction() as cur:
            cur.execute("SELECT status FROM agent_runs WHERE run_id=%s FOR UPDATE", (ctx.run_id,))
            row = cur.fetchone()
            if not row or row[0] != "running":
                return False
            cur.execute(
                """UPDATE session_messages SET metadata = metadata || jsonb_build_object(
                       'dispatched_writes', COALESCE(metadata->'dispatched_writes', '{}'::jsonb)
                                           || jsonb_build_object(%s::text, %s::text))
                   WHERE msg_id = (SELECT max(msg_id) FROM session_messages
                       WHERE thread_id=%s AND metadata->>'trace_id'=%s AND role='assistant'
                         AND tool_calls @> %s::jsonb)""",
                (call_id, op_key, ctx.thread_id, ctx.trace_id, json.dumps([{"id": call_id}])),
            )
            if not cur.rowcount:
                raise LookupError("找不到写入工具对应的调用记录")
            return True

    @staticmethod
    def _close_missing_tools(cur, thread_id, trace_id, reason):
        cur.execute(
            """INSERT INTO session_messages(thread_id, role, content, tool_call_id, name, metadata)
               SELECT m.thread_id, 'tool',
                      CASE WHEN w.op_key IS NULL THEN %s ELSE
                          concat('[write_outcome_unknown] 写入结果待核对，请用操作 ID ', w.op_key, ' 查询业务系统后再决定是否重试。')
                      END, c->>'id', c->>'name',
                      jsonb_build_object('trace_id', m.metadata->>'trace_id', 'ok', false, 'cancelled', true,
                            'step_key', concat('tool:', m.metadata->>'model_step', ':', c->>'id'))
                      || jsonb_strip_nulls(jsonb_build_object('op_key', w.op_key))
               FROM session_messages m CROSS JOIN LATERAL jsonb_array_elements(m.tool_calls) AS c
               CROSS JOIN LATERAL (SELECT m.metadata->'dispatched_writes'->>(c->>'id') AS op_key) w
               WHERE m.thread_id=%s AND m.metadata->>'trace_id'=%s AND m.role='assistant'
                 AND NOT EXISTS (
                   SELECT 1 FROM session_messages t WHERE t.thread_id=m.thread_id AND t.msg_id>m.msg_id
                   AND t.role='tool' AND t.tool_call_id=c->>'id' AND t.metadata->>'trace_id'=%s)
               ORDER BY m.msg_id""",
            (reason, thread_id, trace_id, trace_id),
        )

    def _cancel_expired_approval(self, cur, run_id, review_id):
        """Caller holds the run lock, so a concurrent decision is visible to this statement."""
        cur.execute(
            """UPDATE agent_runs r SET status='cancelled', cancel_requested_at=now(), updated_at=now()
               FROM tool_approvals a
               WHERE r.run_id=%s AND r.status='paused' AND a.run_id=r.run_id
                 AND a.review_id=r.resume_review_id AND a.review_id=%s AND a.decision='pending'
                 AND a.expires_at<=clock_timestamp()
               RETURNING r.thread_id, r.trace_id""", (run_id, review_id),
        )
        row = cur.fetchone()
        if row:
            self._close_missing_tools(cur, row[0], row[1], "[cancelled] 审批已过期")
        return row is not None

    def create_run(self, rec: RunRecord, *, scope=None) -> Tuple[bool, Optional[str]]:
        import psycopg

        try:
            with self.transaction() as cur:
                cur.execute("SELECT thread_id FROM agent_threads WHERE thread_id=%s AND actor_id=%s FOR NO KEY UPDATE",
                            (rec.thread_id, rec.actor_id))
                if not cur.fetchone():
                    raise LookupError("会话不存在")
                # The thread row serializes admissions, including retries after completion.
                cur.execute("""SELECT run_id FROM agent_runs
                               WHERE actor_id=%s AND thread_id=%s AND request_id=%s
                               ORDER BY created_at DESC, run_id DESC LIMIT 1""",
                            (rec.actor_id, rec.thread_id, rec.request_id))
                if cur.fetchone():
                    return False, "此请求已提交，请查询原运行"
                cur.execute("""SELECT run_id,resume_review_id FROM agent_runs
                               WHERE thread_id=%s AND status='paused' FOR UPDATE""", (rec.thread_id,))
                paused = cur.fetchone()
                if paused:
                    self._cancel_expired_approval(cur, *paused)
                cur.execute(
                    """INSERT INTO agent_runs
                       (run_id,thread_id,actor_id,trace_id,request_id,status,actor_scope,model_name,depth,max_depth)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        rec.run_id,
                        rec.thread_id,
                        rec.actor_id,
                        rec.trace_id,
                        rec.request_id,
                        rec.status,
                        json.dumps(asdict(scope)) if scope else None,
                        rec.model_name,
                        rec.depth,
                        rec.max_depth,
                    ),
                )
            return True, None
        except psycopg.errors.UniqueViolation:
            return False, "当前对话已有正在执行或待审批的任务，请等待完成或先点击停止"

    def get_run(self, run_id: str) -> Optional[RunRecord]:
        with self.transaction() as cur:
            cur.execute(f"SELECT {self._RUN_COLS} FROM agent_runs WHERE run_id=%s", (run_id,))
            row = cur.fetchone()
            return RunRecord(*row) if row else None

    def find_request_run_id(self, actor_id: str, thread_id: str, request_id: str) -> Optional[str]:
        with self.transaction() as cur:
            cur.execute(
                """SELECT run_id FROM agent_runs WHERE actor_id=%s AND thread_id=%s AND request_id=%s
                   ORDER BY created_at DESC, run_id DESC LIMIT 1""",
                (actor_id, thread_id, request_id),
            )
            row = cur.fetchone()
            return row[0] if row else None

    def get_active_run(self, thread_id: str) -> Optional[RunRecord]:
        with self.transaction() as cur:
            cur.execute(
                f"SELECT {self._RUN_COLS} FROM agent_runs WHERE thread_id=%s "
                "AND status IN ('running','paused') ORDER BY created_at DESC LIMIT 1",
                (thread_id,),
            )
            row = cur.fetchone()
            return RunRecord(*row) if row else None

    def mark_run_cancelled(self, run_id: str) -> Optional[RunRecord]:
        with self.transaction() as cur:
            cur.execute(
                f"""UPDATE agent_runs
                    SET status='cancelled', cancel_requested_at=COALESCE(cancel_requested_at, now()),
                        updated_at=now()
                    WHERE run_id=%s AND status IN ('running','paused')
                    RETURNING {self._RUN_COLS}""",
                (run_id,),
            )
            row = cur.fetchone()
            if row:
                self._close_missing_tools(cur, row[1], row[3], "[cancelled] 工具执行已中止")
                return RunRecord(*row)
            cur.execute(f"SELECT {self._RUN_COLS} FROM agent_runs WHERE run_id=%s", (run_id,))
            row = cur.fetchone()
            return RunRecord(*row) if row else None

    def transition_run_status(
        self,
        run_id: str,
        *,
        expected: Tuple[str, ...],
        new_status: str,
        review_id: Optional[str] = None,
        error_detail: Optional[str] = None,
    ) -> Optional[RunRecord]:
        with self.transaction() as cur:
            cur.execute(
                f"""UPDATE agent_runs
                    SET status=%s, resume_review_id=%s,
                        error_detail=COALESCE(%s, error_detail), updated_at=now()
                    WHERE run_id=%s AND status = ANY(%s)
                    RETURNING {self._RUN_COLS}""",
                (new_status, review_id, error_detail, run_id, list(expected)),
            )
            row = cur.fetchone()
            if row and new_status == "failed":
                self._close_missing_tools(cur, row[1], row[3], "[interrupted] 运行失败，工具未返回结果")
            if row and new_status == "cancelled":
                self._close_missing_tools(cur, row[1], row[3], "[cancelled] 工具执行已中止")
            return RunRecord(*row) if row else None

    def heartbeat_run(self, run_id: str) -> bool:
        """Refresh `updated_at` lease timestamp for an actively executing run."""
        with self.transaction() as cur:
            cur.execute(
                """UPDATE agent_runs
                   SET updated_at=clock_timestamp()
                   WHERE run_id=%s AND status='running'
                   RETURNING run_id""",
                (run_id,),
            )
            return cur.fetchone() is not None

    def reap_stale_runs(
        self,
        stale_after_sec: float = 120.0,
        *,
        thread_id: Optional[str] = None,
        error_detail: str = "stale_run_recovered",
    ) -> int:
        """Mark zombie `running` runs whose lease expired as `failed` (never touches `paused`)."""
        threshold = max(0.0, float(stale_after_sec))
        with self.transaction() as cur:
            if thread_id:
                cur.execute(
                    """UPDATE agent_runs
                       SET status='failed',
                           error_detail=COALESCE(error_detail, %s),
                           updated_at=clock_timestamp()
                       WHERE status='running'
                         AND thread_id=%s
                         AND updated_at < clock_timestamp() - (%s * interval '1 second')
                       RETURNING thread_id,trace_id""",
                    (error_detail, thread_id, threshold),
                )
            else:
                cur.execute(
                    """UPDATE agent_runs
                       SET status='failed',
                           error_detail=COALESCE(error_detail, %s),
                           updated_at=clock_timestamp()
                       WHERE status='running'
                         AND updated_at < clock_timestamp() - (%s * interval '1 second')
                       RETURNING thread_id,trace_id""",
                    (error_detail, threshold),
                )
            stale = cur.fetchall()
            for tid, trace in stale:
                self._close_missing_tools(cur, tid, trace, "[interrupted] 执行进程已退出")
            return len(stale)
