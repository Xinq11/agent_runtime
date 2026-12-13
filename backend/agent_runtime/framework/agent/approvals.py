"""Approval authorization, durable handoff, and startup recovery mixin for `AgentRuntimeApp`."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
from typing import Any, Dict, Optional

from agent_runtime.framework.agent.runner import RunLifecycleMixin
from agent_runtime.framework.core.capacity import CapacityExceeded
from agent_runtime.framework.core.contracts import (
    ApprovalDecision,
    ApprovalTicket,
    AuthScope,
    ExecutionContext,
)
from agent_runtime.framework.core.runs import RunNotFoundError, RunStateError
from agent_runtime.framework.core.security import AccessController, ResourceRef, enforce_check


class ApprovalHandoffMixin(RunLifecycleMixin):
    """High-risk approval authorization, shielded handoff, and restart recovery."""

    access_controller: AccessController

    async def resume_approval(
        self,
        *,
        thread_id: str,
        decision: ApprovalDecision,
        scope: Optional[AuthScope] = None,
    ) -> Dict[str, Any]:
        caller = scope or self.default_identity()
        ticket = await self.authorize_approval(decision.review_id, caller, thread_id=thread_id or "")
        decision = replace(decision, approver_id=caller.user_id)
        return await self.start_approval_resume(ticket, decision)

    async def authorize_approval(
        self, review_id: str, caller: AuthScope, *, thread_id: Optional[str]
    ) -> ApprovalTicket:
        ticket = await asyncio.to_thread(self.store.get_approval_ticket, review_id)
        if ticket is None or (thread_id is not None and ticket.thread_id != thread_id):
            raise RunNotFoundError("审批单不存在")

        await enforce_check(
            self.access_controller,
            caller,
            "approval:decide",
            ResourceRef(
                kind="approval",
                id=review_id,
                owner_id=ticket.actor_id,
                attrs={"tool_name": ticket.tool_name, "thread_id": ticket.thread_id},
            ),
        )
        return ticket

    async def start_approval_resume(self, ticket, decision, start=None):
        # Disconnecting the SDK or HTTP caller does not cancel an accepted decision.
        async def handoff():
            if self._stopping:
                raise CapacityExceeded("服务正在关闭")
            async with self.run_capacity.slot() as hold:
                await asyncio.to_thread(self.store.begin_approval_resume, ticket.run_id, decision)
                if self._stopping:
                    return {"run_id": ticket.run_id, "status": "paused"}
                claim = await asyncio.to_thread(
                    self.store.acquire_approval_execution, ticket.run_id, ticket.review_id
                )
                if self._stopping:
                    await asyncio.to_thread(
                        self.store.finish_approval_resume,
                        ticket.run_id,
                        ticket.review_id,
                        "paused",
                        ticket.review_id,
                    )
                    raise CapacityExceeded("服务正在关闭")
                if start is not None:
                    return await start(claim, hold)
                return await self.execute_resume(ticket, claim)

        return await asyncio.shield(self._own_approval(handoff()))

    async def recover_approval_handoffs(self):
        """Drain committed decisions in the background, within the same run limit."""
        tickets = await asyncio.to_thread(self.store.list_unclaimed_approval_decisions)
        remaining = iter(tickets)

        async def recover():
            for ticket in remaining:
                try:
                    async with self.run_capacity.slot(wait=True):
                        if self._stopping:
                            return
                        claim = await asyncio.to_thread(
                            self.store.acquire_approval_execution, ticket.run_id, ticket.review_id
                        )
                        await self.execute_resume(ticket, claim)
                except RunStateError:
                    continue  # Another worker already claimed this ticket.
                except Exception:
                    logging.getLogger(__name__).exception("Approval recovery failed: %s", ticket.review_id)

        for _ in range(min(len(tickets), self.run_capacity.limit)):
            self._own_approval(recover())

    def _own_approval(self, coroutine):
        def finished(task):
            self._approval_owners.discard(task)
            if not task.cancelled():
                error = task.exception()
                if error is not None and not isinstance(error, (RunStateError, CapacityExceeded)):
                    logging.getLogger(__name__).error("Approval execution failed", exc_info=error)

        owner = asyncio.create_task(coroutine)
        self._approval_owners.add(owner)
        owner.add_done_callback(finished)
        return owner

    async def execute_resume(self, ticket, claim):
        scope, trace_id, request_id = claim
        ctx = ExecutionContext(trace_id, ticket.thread_id, AuthScope(**scope), request_id, run_id=ticket.run_id)
        return await self.execute_run_state(ctx, review_id=ticket.review_id)
