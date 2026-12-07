"""High-risk tool approval resume route for real-time SSE streaming."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from agent_runtime.api.chat_stream import stream_run_sse
from agent_runtime.api.deps import caller_scope_async, capacity_response
from agent_runtime.api.schemas import ApprovalResumeRequest
from agent_runtime.framework.context.memory import ContextWindowExceeded
from agent_runtime.framework.core.contracts import ApprovalDecision, ModelNotConfiguredError
from agent_runtime.framework.core.runs import ApprovalExpiredError, RunNotFoundError, RunStateError
from agent_runtime.framework.core.security import AccessControlError, AuthorizationError

router = APIRouter(tags=["Conversation & Runs"])


@router.post("/approvals/{review_id}/resume/sse", summary="流式推送高危审批恢复后的工具进度、Token 与连续审批事件")
async def resume_approval_sse(review_id: str, req: Request, body: ApprovalResumeRequest):
    runtime = req.app.state.runtime
    scope = await caller_scope_async(req)

    try:
        ticket = await runtime.authorize_approval(review_id, scope, thread_id=body.thread_id or None)
    except RunNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(exc.status_code, exc.reason) from exc
    except AccessControlError as exc:
        raise HTTPException(503, str(exc)) from exc

    is_clarification = (
        ticket.tool_name == "ask_user" or ticket.summary.get("kind") == "clarification"
    )
    if is_clarification:
        approved = True if body.approved is None else body.approved
        reason = body.answer if body.answer is not None else body.reason
    else:
        if body.approved is None:
            raise HTTPException(422, "审批操作必须明确指定 approved=true 或 approved=false")
        approved = body.approved
        reason = body.reason or (body.answer or "")

    decision = ApprovalDecision(review_id, approved, scope.user_id, reason)

    async def open_stream(claim, hold):
        return stream_run_sse(
            runtime,
            run_id=ticket.run_id,
            hold_until_done=hold,
            thread_id=ticket.thread_id,
            execute_fn=lambda: runtime.execute_resume(ticket, claim),
            passthru_errors=(RunStateError, ValueError, ModelNotConfiguredError, ContextWindowExceeded),
            error_fallback="审批恢复执行失败，请检查模型配置和服务日志",
        )

    try:
        with capacity_response():
            return await runtime.start_approval_resume(ticket, decision, open_stream)
    except ApprovalExpiredError as exc:
        raise HTTPException(410, str(exc)) from exc
    except (RunStateError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
