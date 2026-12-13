"""Durable Run lifecycle mixin for `AgentRuntimeApp` (turn admission, execution, abort)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from functools import partial
import time
from typing import Any, Dict, Optional, Tuple
from uuid import NAMESPACE_URL, uuid5

from agent_runtime.framework.core.capacity import CapacityExceeded, WorkCapacity
from agent_runtime.framework.core.config import uid
from agent_runtime.framework.core.contracts import (
    AuthScope,
    ExecutionContext,
    RunRecord,
    WriteReconciliationRequired,
)
from agent_runtime.framework.core.contracts.messages import AttachmentVersionUnavailable
from agent_runtime.framework.core.runs import RunService, RunStateError
from agent_runtime.framework.core.storage import StorageProtocol
from agent_runtime.framework.core.workflow import trace_phase


class RunLifecycleMixin:
    """Turn preparation, durable Run state transitions, and abort handling."""

    store: StorageProtocol
    run_service: RunService
    run_capacity: WorkCapacity
    _default_identity: AuthScope

    def default_identity(self) -> AuthScope:
        return self._default_identity

    async def prepare_turn_run(
        self,
        *,
        ctx: Optional[ExecutionContext] = None,
        thread_id: Optional[str] = None,
        scope: Optional[AuthScope] = None,
        request_id: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Tuple[ExecutionContext, RunRecord]:
        """Unified thread-ownership verification + Run creation shared by SDK and HTTP."""
        if ctx is not None and request_id is not None and request_id != ctx.request_id:
            raise ValueError("request_id 与 ctx.request_id 不一致")
        if ctx is None:
            scope = scope or self.default_identity()
            if not thread_id and request_id:
                # A retry of the first turn may not yet know the server-assigned thread ID.
                key = f"agent-runtime:first-turn:{len(scope.user_id)}:{scope.user_id}:{request_id}"
                thread_id = f"th_{uuid5(NAMESPACE_URL, key).hex}"
            ctx = ExecutionContext(
                trace_id=trace_id or uid("tr"),
                thread_id=thread_id or uid("th"),
                request_id=request_id or uid("req"),
                auth_scope=scope,
            )
        await asyncio.to_thread(
            self.store.create_thread,
            ctx.auth_scope,
            ctx.thread_id,
            "新对话",
        )
        admission = asyncio.create_task(
            asyncio.to_thread(
                self.run_service.start_run,
                scope=ctx.auth_scope,
                thread_id=ctx.thread_id,
                trace_id=ctx.trace_id,
                request_id=ctx.request_id,
                run_id=ctx.run_id or None,
                model_name=ctx.model_name,
                depth=ctx.depth,
                max_depth=ctx.max_depth,
            )
        )
        try:
            run = await asyncio.shield(admission)
        except asyncio.CancelledError:
            # The PG transaction may still acquire its row after the HTTP caller leaves.
            try:
                abandoned = await admission
            except Exception:
                pass
            else:
                await asyncio.to_thread(self.run_service.mark_finished, abandoned.run_id, status="cancelled")
            raise
        ctx.run_id = run.run_id
        return ctx, run

    async def execute_run_state(self, request_ctx, *, user_text=None, review_id=None, start_ms=None):
        """Run a normal turn or an approval resume while keeping durable Run state in sync."""
        if self._stopping:
            if review_id:
                await asyncio.to_thread(
                    self.store.finish_approval_resume, request_ctx.run_id, review_id, "paused", review_id
                )
            else:
                await asyncio.to_thread(self.run_service.mark_finished, request_ctx.run_id, status="cancelled")
            raise CapacityExceeded("服务正在关闭")
        service = self.run_service
        run_id, trace_id = request_ctx.run_id, request_ctx.trace_id
        start_ms = start_ms if start_ms is not None else int(time.time() * 1000)
        default_token_budget = getattr(self, "max_tokens_per_run", 0) or None
        ctx = replace(
            request_ctx,
            on_event=partial(self._dispatch_event, request_listener=request_ctx.on_event),
            is_cancelled=lambda: request_ctx.check_cancelled() or bool(run_id and service.is_cancelled(run_id)),
            parent_span_id=request_ctx.parent_span_id or f"{trace_id}_root",
            run_token_budget=request_ctx.run_token_budget if request_ctx.run_token_budget is not None else default_token_budget,
        )
        if run_id:
            service.attach_task(run_id, asyncio.current_task())
        cancelled = {"run_id": run_id, "status": "cancelled", "final_answer": ""}
        try:
            if run_id:
                rec = await asyncio.to_thread(service.get_run_by_id, run_id)
                ctx.model_name = rec.model_name
                ctx.depth, ctx.max_depth = rec.depth, rec.max_depth
                if rec.status == "cancelled":
                    return cancelled
                if rec.status != "running":
                    raise RunStateError(f"运行当前状态为 {rec.status}")
            try:
                if user_text is not None:
                    model_text = await self.middlewares.run_transform_user_input(user_text, ctx)
                    await asyncio.to_thread(
                        self.store.record_turn_start,
                        ctx.thread_id,
                        trace_id,
                        user_text,
                        attachment_hashes=ctx.attachment_hashes,
                        model_text=model_text,
                    )
                    await ctx.emit("message_saved", {"trace_id": trace_id})
                async with trace_phase(self.store, ctx, start_ms, obs=self.obs, is_resume=bool(review_id)) as phase:
                    result = await self.execute_loop(ctx, resume=bool(review_id))
                    phase.status = "paused" if result.get("__interrupt__") else "ok"
            except Exception as exc:
                if run_id and await self._record_run_failure(run_id, exc):
                    return cancelled
                raise

            if run_id:
                status = await self._finish_run_phase(run_id, review_id, result.get("__interrupt__", []))
                if status == "cancelled":
                    return cancelled
                result.update(run_id=run_id, status=status)
            result.update(
                thread_id=ctx.thread_id,
                trace_id=trace_id,
                request_id=ctx.request_id,
                scope=asdict(ctx.auth_scope),
                start_ms=start_ms,
            )
            if review_id:
                result["resume"] = True
            return result
        except asyncio.CancelledError:
            if run_id and review_id:
                rec = await asyncio.to_thread(service.get_run_by_id, run_id)
                if rec.status != "cancelled":
                    # On graceful shutdown, release unconsumed approval runs back to paused for restart recovery.
                    if self._stopping:
                        ticket = await asyncio.to_thread(self.store.get_approval_ticket, review_id)
                        if ticket is not None and ticket.consumed_at is None:
                            await asyncio.to_thread(
                                self.store.finish_approval_resume, run_id, review_id, "paused", review_id
                            )
                    raise
            elif run_id:
                await asyncio.to_thread(service.mark_finished, run_id, status="cancelled")
            return cancelled
        finally:
            if run_id:
                service.detach_task(run_id, asyncio.current_task())

    async def _record_run_failure(self, run_id: str, exc: Exception) -> bool:
        """Record a run failure; returns True if concurrent cancellation already took effect."""
        service = self.run_service
        try:
            rec = await asyncio.to_thread(service.get_run_by_id, run_id)
            if rec.status == "cancelled":
                return True
            detail = str(exc) if isinstance(exc, WriteReconciliationRequired) else type(exc).__name__
            if isinstance(exc, AttachmentVersionUnavailable):
                detail = f"{exc.code}: {exc}"
            await asyncio.to_thread(service.mark_finished, run_id, status="failed", error_detail=detail)
        except Exception as storage_error:
            if isinstance(exc, WriteReconciliationRequired):
                raise exc from storage_error
            raise
        return False

    async def _finish_run_phase(self, run_id, review_id, tickets) -> str:
        """Commit the phase-end Run status transition and return the confirmed status."""
        service = self.run_service
        status = "paused" if tickets else "completed"
        if review_id:
            next_review = tickets[0]["review_id"] if tickets else None
            transition = await asyncio.to_thread(
                self.store.finish_approval_resume, run_id, review_id, status, next_review
            )
        elif tickets:
            transition = await asyncio.to_thread(service.mark_paused, run_id, tickets[0]["review_id"])
        else:
            transition = await asyncio.to_thread(service.mark_finished, run_id, status=status)
        if transition is None:
            if (await asyncio.to_thread(service.get_run_by_id, run_id)).status == "cancelled":
                return "cancelled"
            raise RunStateError("运行状态已变更")
        return status

    async def run_turn(
        self,
        user_text: str,
        *,
        ctx: Optional[ExecutionContext] = None,
        thread_id: Optional[str] = None,
        scope: Optional[AuthScope] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a new turn under the single-active-run constraint."""
        async with self.run_capacity.slot():
            ctx, _ = await self.prepare_turn_run(
                ctx=ctx, thread_id=thread_id, scope=scope, request_id=request_id,
            )
            return await self.execute_run_state(ctx, user_text=user_text)

    async def abort_run(
        self,
        *,
        scope: Optional[AuthScope] = None,
        run_id: Optional[str] = None,
        thread_id: Optional[str] = None,
    ):
        return await asyncio.to_thread(
            self.run_service.request_abort,
            scope=scope or self.default_identity(),
            run_id=run_id,
            thread_id=thread_id,
        )
