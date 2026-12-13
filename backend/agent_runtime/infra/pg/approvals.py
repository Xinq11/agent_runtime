"""PostgreSQL repository mixin for high-risk approvals and ordered approval resumption."""

from __future__ import annotations

import json
from typing import Optional
from uuid import uuid4

from agent_runtime.framework.core.config import env_int
from agent_runtime.framework.core.contracts import (
    ApprovalDecision,
    ApprovalTicket,
    RunRecord,
)
from agent_runtime.framework.core.runs import ApprovalExpiredError, RunStateError
from agent_runtime.infra.pg.runs import PgRunsMixin, cancel_expired_approval


class PgApprovalsMixin(PgRunsMixin):
    """Transactional approval ticket consumption and run transitions."""

    _TICKET = """review_id,thread_id,actor_id,op_key,tool_name,args_hash,summary,
                 extract(epoch from expires_at)::float8,decision,approver_id,
                 extract(epoch from consumed_at)::float8,run_id,reason"""
    @staticmethod
    def _lock_op(cur, key: str) -> None:
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    def get_or_create_approval(
        self, ctx, op_key, tool_name, args_hash, summary, ttl_sec=None
    ) -> ApprovalTicket:
        if ttl_sec is None:
            ttl_sec = env_int("AGENT_APPROVAL_TTL_SEC", 3600)
        actor = ctx.auth_scope.user_id
        fields = (ctx.thread_id, actor, op_key, tool_name, args_hash)
        with self.transaction() as cur:
            self._lock_op(cur, op_key)
            cur.execute(
                f"""SELECT {self._TICKET} FROM tool_approvals
                    WHERE (thread_id,actor_id,op_key,tool_name,args_hash)
                        = (%s,%s,%s,%s,%s)
                      AND run_id=%s
                    ORDER BY expires_at DESC LIMIT 1""",
                (*fields, ctx.run_id or ""),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"""INSERT INTO tool_approvals
                        (review_id,thread_id,actor_id,op_key,tool_name,args_hash,
                         summary,expires_at,run_id)
                        VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,
                                clock_timestamp()+%s*interval '1 second',%s) RETURNING {self._TICKET}""",
                    (uuid4().hex, *fields, json.dumps(summary), ttl_sec, ctx.run_id or ""),
                )
                row = cur.fetchone()
            return ApprovalTicket(*row)

    def get_approval_ticket(self, review_id: str) -> Optional[ApprovalTicket]:
        """Look up an approval ticket by `review_id` (caller authorization enforced in runtime)."""
        with self.transaction() as cur:
            cur.execute(
                f"SELECT {self._TICKET} FROM tool_approvals WHERE review_id=%s",
                (review_id,),
            )
            row = cur.fetchone()
            return ApprovalTicket(*row) if row else None

    def begin_approval_resume(self, run_id, decision: ApprovalDecision):
        """Persist an immutable decision while the run is still available for handoff."""
        with self.transaction() as cur:
            cur.execute("SELECT status,resume_review_id,actor_scope,error_detail FROM agent_runs WHERE run_id=%s FOR UPDATE",
                        (run_id,))
            run = cur.fetchone()
            if not run:
                raise RunStateError("运行不存在")
            if run[3] == "approval_expired" and run[1] == decision.review_id:
                raise ApprovalExpiredError("审批已过期，本次任务已取消")
            if run[0] != "paused":
                raise RunStateError("审批单未处于暂停状态")
            if run[1] is not None and run[1] != decision.review_id:
                raise RunStateError("请先处理当前待审批单")
            if run[2] is None:
                raise RunStateError("旧运行缺少执行身份，请先取消后重新发起")
            if not decision.approver_id or type(decision.approved) is not bool:
                raise ValueError("invalid_approval_decision")
            verdict = "approved" if decision.approved else "rejected"
            cur.execute(
                """UPDATE tool_approvals SET decision=%s, approver_id=%s, reason=%s
                   WHERE review_id=%s AND run_id=%s AND consumed_at IS NULL
                     AND ((decision='pending' AND expires_at>clock_timestamp())
                          OR (decision=%s AND approver_id=%s AND reason=%s))""",
                (verdict, decision.approver_id, decision.reason, decision.review_id, run_id,
                 verdict, decision.approver_id, decision.reason),
            )
            if cur.rowcount == 1:
                cur.execute("UPDATE agent_runs SET resume_review_id=%s WHERE run_id=%s",
                            (decision.review_id, run_id))
                return
            if not cancel_expired_approval(cur, run_id, decision.review_id):
                raise RunStateError("该审批已处理或与运行不匹配")
        # Commit cancellation and the tool history before reporting the expired ticket.
        raise ApprovalExpiredError("审批已过期，本次任务已取消")

    def list_unclaimed_approval_decisions(self):
        with self.transaction() as cur:
            cur.execute(f"""SELECT {self._TICKET} FROM tool_approvals a
                            WHERE decision IN ('approved','rejected') AND consumed_at IS NULL
                              AND EXISTS (SELECT 1 FROM agent_runs r WHERE r.status='paused'
                                  AND r.resume_review_id=a.review_id AND r.run_id=a.run_id)""")
            return [ApprovalTicket(*row) for row in cur.fetchall()]

    def acquire_approval_execution(self, run_id, review_id):
        """Exactly one executor may take a saved decision, including after restart."""
        with self.transaction() as cur:
            cur.execute("""UPDATE agent_runs r SET status='running', updated_at=clock_timestamp()
                           FROM tool_approvals a
                           WHERE r.run_id=%s AND r.status='paused' AND r.resume_review_id=%s
                             AND a.run_id=r.run_id AND a.review_id=r.resume_review_id
                             AND a.decision IN ('approved','rejected') AND a.consumed_at IS NULL
                           RETURNING r.actor_scope, r.trace_id, r.request_id""",
                        (run_id, review_id))
            row = cur.fetchone()
            if not row:
                raise RunStateError("审批已被接管或运行已结束")
            return row

    def finish_approval_resume(self, run_id, review_id, status, next_review_id):
        with self.transaction() as cur:
            cur.execute(f"""UPDATE agent_runs SET status=%s, resume_review_id=%s,
                          updated_at=clock_timestamp()
                          WHERE run_id=%s AND status='running' AND resume_review_id=%s
                          RETURNING {self._RUN_COLS}""", (status, next_review_id, run_id, review_id))
            row = cur.fetchone()
            if row is None:
                return None
            return RunRecord(*row)

    def consume_approval(self, ticket, ctx):
        with self.transaction() as cur:
            cur.execute("SELECT status, resume_review_id FROM agent_runs WHERE run_id=%s FOR SHARE", (ctx.run_id,))
            if cur.fetchone() != ("running", ticket.review_id):
                return "approval_mismatch"
            if ticket.decision == "rejected":
                return "approval_rejected"
            cur.execute(
                """UPDATE tool_approvals SET consumed_at=clock_timestamp()
                   WHERE review_id=%s AND decision='approved' AND consumed_at IS NULL
                     AND expires_at>clock_timestamp() RETURNING review_id""",
                (ticket.review_id,),
            )
            if not cur.fetchone():
                return "approval_consumed" if ticket.consumed_at is not None else "approval_expired"
        return None
