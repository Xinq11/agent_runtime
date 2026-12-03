"""High-risk tool approval resume route for real-time SSE streaming."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request

from agent_runtime.api.chat_stream import stream_run_sse
from agent_runtime.api.deps import caller_scope_async
from agent_runtime.api.schemas import ApprovalResumeRequest
from agent_runtime.framework.context.memory import ContextWindowExceeded
from agent_runtime.framework.core.contracts import ApprovalDecision, ModelNotConfiguredError
from agent_runtime.framework.core.runs import RunStateError
from agent_runtime.framework.core.security import (
    AccessControlError,
    AuthorizationError,
    ResourceRef,
    enforce_check,
)

router = APIRouter(tags=["Conversation & Runs"])


async def _authorize_ticket(review_id: str, req: Request, body: ApprovalResumeRequest):
    runtime = req.app.state.runtime
    scope = await caller_scope_async(req)

    ticket = await asyncio.to_thread(runtime.store.get_approval_ticket, review_id)
    if ticket is None or (body.thread_id and body.thread_id != ticket.thread_id):
        raise HTTPException(404, "审批单不存在")

    try:
        await enforce_check(
            runtime.access_controller,
            scope,
            "approval:decide",
            ResourceRef(
                kind="approval",
                id=review_id,
                owner_id=ticket.actor_id,
                attrs={"tool_name": ticket.tool_name, "thread_id": ticket.thread_id},
            ),
        )
    except AuthorizationError as exc:
        raise HTTPException(exc.status_code, exc.reason) from exc
    except AccessControlError as exc:
        raise HTTPException(503, str(exc)) from exc

    decision = ApprovalDecision(
        review_id,
        body.approved,
        scope.user_id,
        str(body.reason or ""),
    )
    return ticket, decision


@router.post("/approvals/{review_id}/resume/sse", summary="流式推送高危审批恢复后的工具进度、Token 与连续审批事件")
async def resume_approval_sse(review_id: str, req: Request, body: ApprovalResumeRequest):
    runtime = req.app.state.runtime
    ticket, decision = await _authorize_ticket(review_id, req, body)
    try:
        original_scope = await runtime.claim_resume(ticket, decision)
    except (RunStateError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return stream_run_sse(
        runtime,
        run_id=ticket.run_id,
        thread_id=ticket.thread_id,
        execute_fn=lambda: runtime.execute_resume(ticket, original_scope),
        passthru_errors=(RunStateError, ValueError, ModelNotConfiguredError, ContextWindowExceeded),
        error_fallback="审批恢复执行失败，请检查模型配置和服务日志",
    )
