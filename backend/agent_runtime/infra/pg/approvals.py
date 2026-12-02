"""PostgreSQL repository mixin for high-risk approvals and atomic idempotent tool runs."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
import json
from typing import Optional, Tuple
from uuid import uuid4

from agent_runtime.framework.core.approval_rules import make_tool_run_record, validate_approval_ticket
from agent_runtime.framework.core.contracts import (
    ApprovalDecision,
    ApprovalTicket,
    AuthScope,
    RunRecord,
    ToolRunRecord,
)
from agent_runtime.framework.core.runs import RunStateError


class PgApprovalsMixin:
    """Transactional approval ticket consumption and idempotent tool-run claiming."""

    _TICKET = """review_id,thread_id,actor_id,op_key,tool_name,args_hash,policy_rev,summary,
                 extract(epoch from expires_at)::float8,decision,approver_id,
                 extract(epoch from consumed_at)::float8,run_id"""
    _TOOL_RUN = """op_key,actor_id,tool_name,args_hash,status,receipt,result_ref,preview,
                   error_code,extract(epoch from lease_until)::float8"""

    @staticmethod
    def _lock_op(cur, key: str) -> None:
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    def get_or_create_approval(
        self, ctx, op_key, tool_name, args_hash, summary, ttl_sec=600
    ) -> ApprovalTicket:
        actor = ctx.auth_scope.user_id
        fields = (ctx.thread_id, actor, op_key, tool_name, args_hash, ctx.policy_rev)
        with self.transaction() as cur:
            self._lock_op(cur, op_key)
            cur.execute(
                f"""SELECT {self._TICKET} FROM tool_approvals
                    WHERE (thread_id,actor_id,op_key,tool_name,args_hash,policy_rev)
                        = (%s,%s,%s,%s,%s,%s)
                      AND (expires_at>clock_timestamp() OR consumed_at IS NOT NULL OR EXISTS (
                          SELECT 1 FROM agent_runs r WHERE r.run_id=%s AND r.status='running'
                          AND r.resume_review_id=tool_approvals.review_id))
                    ORDER BY expires_at DESC LIMIT 1""",
                (*fields, ctx.run_id or ""),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    f"""INSERT INTO tool_approvals
                        (review_id,thread_id,actor_id,op_key,tool_name,args_hash,
                         policy_rev,summary,expires_at,run_id)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,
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

    def record_approval_decision(self, decision: ApprovalDecision) -> ApprovalTicket:
        with self.transaction() as cur:
            return self._record_decision(cur, decision)

    def _record_decision(self, cur, decision):
        if not decision.approver_id or type(decision.approved) is not bool:
            raise ValueError("invalid_approval_decision")
        value = "approved" if decision.approved else "rejected"
        cur.execute(
            f"""UPDATE tool_approvals SET decision=%s,approver_id=%s
                WHERE review_id=%s AND ((decision='pending' AND expires_at>clock_timestamp())
                OR (decision=%s AND approver_id=%s)) RETURNING {self._TICKET}""",
            (value, decision.approver_id, decision.review_id, value, decision.approver_id),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError("invalid_or_expired_decision")
        return ApprovalTicket(*row)

    @asynccontextmanager
    async def approval_executor(self, run_id):
        # Dedicated autocommit session. No pool slot or transaction is held during inference.
        # Abort never takes this lock. A disconnected worker releases it automatically.
        from psycopg import AsyncConnection

        async with await AsyncConnection.connect(self.dsn, autocommit=True) as conn:
            cur = await conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 1))", (run_id,))
            if not (await cur.fetchone())[0]:
                raise RunStateError("审批正在恢复，请稍后重试")
            yield

    def begin_approval_resume(self, run_id, decision, *, checkpoint_pending):
        """Atomically persist the authorized decision and its run intent, or replay its receipt."""
        with self.transaction() as cur:
            cur.execute("SELECT status,resume_review_id,thread_id FROM agent_runs WHERE run_id=%s FOR UPDATE",
                        (run_id,))
            run = cur.fetchone()
            if not run:
                raise RunStateError("运行不存在")
            ticket = self._record_decision(cur, decision)
            if ticket.thread_id != run[2] or (ticket.run_id and ticket.run_id != run_id):
                raise RunStateError("审批与运行不匹配")
            cur.execute("SELECT resume_receipt FROM tool_approvals WHERE review_id=%s", (decision.review_id,))
            receipt = cur.fetchone()[0]
            if receipt is not None:
                return receipt
            if run[:2] == ("running", decision.review_id):
                return None
            if run[0] != "paused" or not checkpoint_pending:
                raise RunStateError("该运行已取消或审批单未处于暂停状态")
            cur.execute("""UPDATE agent_runs SET status='running', resume_review_id=%s,
                           updated_at=clock_timestamp() WHERE run_id=%s""",
                        (decision.review_id, run_id))
            return None

    def finish_approval_resume(self, run_id, review_id, receipt):
        with self.transaction() as cur:
            cur.execute(f"""UPDATE agent_runs SET status=%s, resume_review_id=NULL,
                          updated_at=clock_timestamp()
                          WHERE run_id=%s AND status='running' AND resume_review_id=%s
                          RETURNING {self._RUN_COLS}""", (receipt["status"], run_id, review_id))
            row = cur.fetchone()
            if row is None:
                return None
            cur.execute("UPDATE tool_approvals SET resume_receipt=%s::jsonb WHERE review_id=%s",
                        (json.dumps(receipt, ensure_ascii=False), review_id))
            return RunRecord(*row)

    def abort_approval_resume_on_error(
        self, run_id: str, review_id: str, *, still_pending: bool, error_detail: str
    ) -> None:
        """Release a failed in-flight approval resume so the thread never wedges in `running`."""
        with self.transaction() as cur:
            if still_pending:
                cur.execute(
                    """UPDATE agent_runs SET status='paused', resume_review_id=NULL,
                              updated_at=clock_timestamp()
                       WHERE run_id=%s AND status='running' AND resume_review_id=%s""",
                    (run_id, review_id),
                )
            else:
                cur.execute(
                    """UPDATE agent_runs SET status='failed', resume_review_id=NULL,
                              error_detail=COALESCE(%s, error_detail), updated_at=clock_timestamp()
                       WHERE run_id=%s AND status='running' AND resume_review_id=%s""",
                    (error_detail, run_id, review_id),
                )

    def pending_approval_resumes(self):
        return self.rows("""SELECT r.run_id,a.review_id,a.thread_id,a.decision,a.approver_id
                            FROM agent_runs r JOIN tool_approvals a ON a.review_id=r.resume_review_id
                            WHERE r.status='running'""")

    def _existing_tool_run(self, cur, requested):
        cur.execute(f"SELECT {self._TOOL_RUN} FROM tool_runs WHERE op_key=%s FOR UPDATE",
                    (requested.op_key,))
        row = cur.fetchone()
        if row is None:
            return None, None
        old = ToolRunRecord(*row)
        if (old.actor_id, old.tool_name, old.args_hash) != (
            requested.actor_id, requested.tool_name, requested.args_hash
        ):
            return replace(requested, status="failed"), "op_key_conflict"
        if old.status == "running":
            cur.execute(f"""UPDATE tool_runs SET status='reconcile', error_code='lease_expired'
                            WHERE op_key=%s AND status='running' AND lease_until<=clock_timestamp()
                            RETURNING {self._TOOL_RUN}""", (old.op_key,))
            expired = cur.fetchone()
            if expired:
                old = ToolRunRecord(*expired)
        return old, None if old.status == "done" else old.error_code or old.status

    def inspect_tool_run(self, ctx, op_key, tool_name, args_hash):
        requested = make_tool_run_record(ctx, op_key, tool_name, args_hash)
        with self.transaction() as cur:
            return self._existing_tool_run(cur, requested)

    def authorize_and_claim_run(
        self, ctx, op_key, tool_name, args_hash, review_id=None, *, timeout_sec=0
    ) -> Tuple[bool, ToolRunRecord, Optional[str]]:
        run = make_tool_run_record(ctx, op_key, tool_name, args_hash)
        run.lease_until += max(0, timeout_sec)
        with self.transaction() as cur:
            self._lock_op(cur, op_key)
            old, error = self._existing_tool_run(cur, run)
            if old is not None:
                return False, old, error
            if review_id is None:
                cur.execute("SELECT 1 FROM tool_approvals WHERE op_key=%s LIMIT 1", (op_key,))
                if cur.fetchone():
                    return False, replace(run, status="failed"), "approval_mismatch"
            else:
                cur.execute("SELECT status,resume_review_id FROM agent_runs WHERE run_id=%s FOR SHARE",
                            (ctx.run_id or "",))
                owner = cur.fetchone()
                if ctx.run_id and (not owner or owner[0] != "running"):
                    return False, replace(run, status="failed"), "run_inactive"
                accepted_resume = bool(owner and owner[1] == review_id)
                cur.execute(
                    f"SELECT {self._TICKET} FROM tool_approvals WHERE review_id=%s FOR UPDATE",
                    (review_id,),
                )
                row = cur.fetchone()
                error = validate_approval_ticket(ApprovalTicket(*row) if row else None, ctx, run,
                                                 accepted_resume=accepted_resume)
                if error:
                    return False, replace(run, status="failed"), error
                cur.execute(
                    """UPDATE tool_approvals SET consumed_at=clock_timestamp()
                       WHERE review_id=%s AND (expires_at>clock_timestamp() OR %s) RETURNING review_id""",
                    (review_id, accepted_resume),
                )
                if not cur.fetchone():
                    return False, replace(run, status="failed"), "approval_expired"
            cur.execute(
                """INSERT INTO tool_runs (op_key,actor_id,thread_id,tool_name,args_hash,status,lease_until)
                   VALUES (%s,%s,(SELECT thread_id FROM agent_threads WHERE thread_id=%s),
                           %s,%s,'running',to_timestamp(%s))""",
                (op_key, run.actor_id, ctx.thread_id, tool_name, args_hash, run.lease_until),
            )
            return True, run, None

    def finish_tool_run(
        self, op_key, *, status, receipt=None, preview=None, result_ref=None, error_code=None
    ) -> ToolRunRecord:
        if status not in ("done", "failed", "reconcile"):
            raise ValueError("invalid run status")
        with self.transaction() as cur:
            cur.execute(
                f"""UPDATE tool_runs SET status=%s,receipt=%s::jsonb,preview=%s,result_ref=%s,error_code=%s
                    WHERE op_key=%s AND status IN ('running','reconcile')
                    RETURNING {self._TOOL_RUN}""",
                (status, json.dumps(receipt), preview, result_ref, error_code, op_key),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(f"SELECT {self._TOOL_RUN} FROM tool_runs WHERE op_key=%s", (op_key,))
                row = cur.fetchone()
                if row is None:
                    raise KeyError(op_key)
            return ToolRunRecord(*row)
