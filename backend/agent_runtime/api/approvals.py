"""High-risk tool approval resume routes (JSON + real-time SSE streaming)."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from agent_runtime.api.chat_stream import stream_run_sse
from agent_runtime.api.deps import caller_scope_async
from agent_runtime.api.schemas import ApprovalResumeRequest
from agent_runtime.framework.context.memory import ContextWindowExceeded
from agent_runtime.framework.core.contracts import ApprovalDecision, ModelNotConfiguredError
from agent_runtime.framework.core.runs import RunNotFoundError, RunStateError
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
    return scope, ticket, decision


@router.post("/approvals/{review_id}/resume", summary="审批同意/拒绝并恢复暂停的 Run")
async def resume_approval(review_id: str, req: Request, body: ApprovalResumeRequest):
    runtime = req.app.state.runtime
    scope, ticket, decision = await _authorize_ticket(review_id, req, body)

    try:
        final = await runtime.resume_approval(thread_id=ticket.thread_id, decision=decision, scope=scope)
    except AuthorizationError as exc:
        raise HTTPException(exc.status_code, exc.reason) from exc
    except AccessControlError as exc:
        raise HTTPException(503, str(exc)) from exc
    except RunNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (RunStateError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc

    if final.get("status") == "cancelled":
        return JSONResponse(
            status_code=409,
            content={
                "detail": "审批恢复已被取消",
                "status": "cancelled",
                "run_id": final.get("run_id"),
                "thread_id": ticket.thread_id,
            },
        )

    tickets = final.get("__interrupt__", [])
    return {
        "ok": True,
        "run_id": final.get("run_id"),
        "thread_id": ticket.thread_id,
        "trace_id": final.get("trace_id"),
        "final_answer": final.get("final_answer", ""),
        "status": "interrupted" if tickets else "completed",
        "interrupts": tickets,
    }


@router.post("/approvals/{review_id}/resume/sse", summary="流式推送高危审批恢复后的工具进度、Token 与连续审批事件")
async def resume_approval_sse(review_id: str, req: Request, body: ApprovalResumeRequest):
    runtime = req.app.state.runtime
    scope, ticket, decision = await _authorize_ticket(review_id, req, body)
    run_id = ticket.run_id or f"resume_{review_id}"
    return stream_run_sse(
        req,
        runtime,
        run_id=run_id,
        thread_id=ticket.thread_id,
        execute_fn=lambda: runtime.resume_approval(
            thread_id=ticket.thread_id,
            decision=replace(decision, approver_id=scope.user_id),
            scope=scope,
        ),
        passthru_errors=(RunStateError, ValueError, ModelNotConfiguredError, ContextWindowExceeded),
        error_fallback="审批恢复执行失败，请检查模型配置和服务日志",
    )
