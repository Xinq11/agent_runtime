"""Streaming SSE chat, shared SSE run envelope runner, durable Run inspection, and safe Abort routes."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import asdict
import logging
from urllib.parse import quote
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple, Type

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from agent_runtime.api.deps import caller_scope_async, capacity_response
from agent_runtime.api.schemas import AbortRequest, ChatRequest
from agent_runtime.framework.context.memory import ContextWindowExceeded
from agent_runtime.framework.core.config import log_event
from agent_runtime.framework.core.contracts import ModelNotConfiguredError, SSEEvent, WriteReconciliationRequired
from agent_runtime.framework.core.contracts.messages import AttachmentVersionUnavailable
from agent_runtime.framework.core.runs import RunConflictError, RunNotFoundError

log = logging.getLogger("agent-runtime.chat")
router = APIRouter(tags=["Conversation & Runs"])


def stream_run_sse(
    runtime: Any,
    *,
    run_id: str,
    thread_id: str,
    trace_id: str = "",
    hold_until_done: Callable[[asyncio.Task], None],
    execute_fn: Callable[[], Awaitable[Dict[str, Any]]],
    require_api_key: bool = False,
    on_unentered_cancel: Optional[Callable[[], Awaitable[None]]] = None,
    on_unentered_error: Optional[Callable[[str], Awaitable[None]]] = None,
    log_lifecycle: bool = False,
    passthru_errors: Tuple[Type[BaseException], ...] = (ModelNotConfiguredError, ContextWindowExceeded),
    error_fallback: str = "执行失败，请检查模型配置和服务日志",
) -> StreamingResponse:
    """Shared SSE streaming envelope used by both `/chat/sse` and `/approvals/{id}/resume/sse`."""
    run_stream = runtime.sse_broker.open(run_id)
    obs = getattr(runtime, "obs", None)
    model = getattr(runtime, "model", None)

    async def worker() -> None:
        entered_execution = False
        try:
            model_cfg = getattr(model, "config", None)
            if require_api_key and model_cfg is not None and not getattr(model_cfg, "api_key", ""):
                if on_unentered_error is not None:
                    await on_unentered_error("ModelNotConfiguredError")
                run_stream.publish(
                    SSEEvent(
                        "error",
                        {
                            "error": "未配置模型 API Key，请先在 .env 设置 LLM_API_KEY。",
                            "trace_id": trace_id,
                            "run_id": run_id,
                        },
                    )
                )
                return

            public_cfg = model_cfg.public() if model_cfg is not None and hasattr(model_cfg, "public") else {}
            meta_payload: Dict[str, Any] = {"run_id": run_id, "thread_id": thread_id, **public_cfg}
            if trace_id:
                meta_payload["trace_id"] = trace_id
            run_stream.publish(SSEEvent("meta", meta_payload))
            if log_lifecycle:
                log_event(obs, "turn_start", trace_id, thread_id, run_id=run_id)

            entered_execution = True
            final = await execute_fn()
            resolved_trace = final.get("trace_id") or trace_id
            resolved_run = final.get("run_id") or run_id
            if final.get("status") == "cancelled":
                if log_lifecycle:
                    log_event(obs, "turn_cancelled", resolved_trace, thread_id, run_id=resolved_run)
                run_stream.publish(
                    SSEEvent("cancelled", {"run_id": resolved_run, "thread_id": thread_id, "trace_id": resolved_trace})
                )
            elif final.get("__interrupt__"):
                run_stream.publish(
                    SSEEvent(
                        "approval_required",
                        {
                            "run_id": resolved_run,
                            "thread_id": thread_id,
                            "trace_id": resolved_trace,
                            "interrupts": final["__interrupt__"],
                        },
                    )
                )
            else:
                run_stream.publish(
                    SSEEvent(
                        "done",
                        {
                            "run_id": resolved_run,
                            "thread_id": thread_id,
                            "trace_id": resolved_trace,
                            "answer": final.get("final_answer", ""),
                        },
                    )
                )
        except asyncio.CancelledError:
            if not entered_execution and on_unentered_cancel is not None:
                await on_unentered_cancel()
            if log_lifecycle:
                log_event(obs, "turn_cancelled", trace_id, thread_id, run_id=run_id)
            with suppress(Exception):
                run_stream.publish(
                    SSEEvent("cancelled", {"run_id": run_id, "thread_id": thread_id, "trace_id": trace_id})
                )
        except Exception as exc:
            log.exception("SSE run failed: run_id=%s trace_id=%s", run_id, trace_id)
            if not entered_execution and on_unentered_error is not None:
                await on_unentered_error(type(exc).__name__)
            if log_lifecycle:
                log_event(obs, "turn_error", trace_id, thread_id, run_id=run_id, error=type(exc).__name__)
            if isinstance(exc, HTTPException):
                detail = exc.detail
            elif isinstance(exc, (WriteReconciliationRequired, AttachmentVersionUnavailable, *passthru_errors)):
                detail = str(exc)
            else:
                detail = error_fallback
            err_payload: Dict[str, Any] = {"error": detail, "run_id": run_id}
            if isinstance(exc, AttachmentVersionUnavailable):
                err_payload["error_code"] = exc.code
            if trace_id:
                err_payload["trace_id"] = trace_id
            run_stream.publish(SSEEvent("error", err_payload))
        finally:
            runtime.sse_broker.close(run_id)

    hold_until_done(asyncio.create_task(worker()))

    async def stream():
        async for ev in run_stream.subscribe():
            yield ev.to_sse_wire()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/runs/{run_id}", summary="查询单次 Run 的持久状态")
async def get_run(run_id: str, req: Request):
    scope = await caller_scope_async(req)
    try:
        rec = await asyncio.to_thread(req.app.state.runtime.run_service.get_run, scope, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    result = asdict(rec)
    resolve_trace = getattr(req.app.state.runtime.store, "resolve_trace_thread", None)
    if resolve_trace is not None:
        try:
            result["message_saved"] = await asyncio.to_thread(resolve_trace, scope, rec.trace_id) == rec.thread_id
        except LookupError:
            result["message_saved"] = False
    prefix = AttachmentVersionUnavailable.code + ": "
    if (rec.error_detail or "").startswith(prefix):
        result.update(error_code=AttachmentVersionUnavailable.code, error_detail=rec.error_detail[len(prefix):])
    return result


@router.post("/chat/abort", status_code=202, summary="主动中止正在执行或待审批的 Run")
async def abort_chat(req: Request, body: AbortRequest):
    scope = await caller_scope_async(req)
    runtime = req.app.state.runtime
    try:
        rec = await runtime.abort_run(
            scope=scope, run_id=body.run_id, thread_id=body.thread_id
        )
    except RunNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    obs = getattr(runtime, "obs", None)
    log_event(
        obs, "turn_aborted",
        rec.trace_id,
        rec.thread_id,
        run_id=rec.run_id,
        status=rec.status,
        msg=f"Run {rec.run_id} abort requested -> status={rec.status}",
    )
    return {"ok": True, "run": asdict(rec)}


@router.post("/chat/sse", summary="发起流式对话")
async def chat_sse(req: Request, body: ChatRequest):
    text = body.message
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(422, "message 不能为空")

    scope = await caller_scope_async(req)
    runtime = req.app.state.runtime
    with capacity_response():
        async with runtime.run_capacity.slot() as hold:
            return await _start_chat(runtime, body, scope, hold)


async def _start_chat(runtime, body, scope, hold):
    text = body.message
    run_service = runtime.run_service

    try:
        ctx, run_rec = await runtime.prepare_turn_run(
            text,
            scope=scope,
            thread_id=body.thread_id or None,
            request_id=body.request_id or None,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except RunConflictError as exc:
        headers = {"Location": f"../runs/{quote(exc.run_id, safe='')}"} if exc.run_id else None
        raise HTTPException(409, str(exc), headers=headers) from exc

    tid, trace, request_id = ctx.thread_id, ctx.trace_id, ctx.request_id

    async def _on_cancel() -> None:
        await asyncio.to_thread(run_service.mark_finished, run_rec.run_id, status="cancelled")

    async def _on_error(err_name: str) -> None:
        await asyncio.to_thread(run_service.mark_finished, run_rec.run_id, status="failed", error_detail=err_name)

    return stream_run_sse(
        runtime,
        run_id=run_rec.run_id,
        hold_until_done=hold,
        thread_id=tid,
        trace_id=trace,
        execute_fn=lambda: runtime.execute_run_state(
            run_id=run_rec.run_id,
            scope=scope,
            thread_id=tid,
            trace_id=trace,
            request_id=request_id,
            user_text=text,
            attachment_hashes=body.attachment_hashes,
        ),
        require_api_key=True,
        on_unentered_cancel=_on_cancel,
        on_unentered_error=_on_error,
        log_lifecycle=True,
    )
