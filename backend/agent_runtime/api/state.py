"""Thread Trace waterfall, summary cursor, workspace files, context budget, and event log snapshot route."""

from __future__ import annotations

import asyncio
from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Request

from agent_runtime.api.deps import caller_scope_async, require_access_async
from agent_runtime.framework.context.memory import ContextBudget, _msg_tokens
from agent_runtime.framework.core.contracts import ExecutionContext, Message, estimate_tokens
from agent_runtime.framework.core.model_step import filter_visible_tools, model_step_options
from agent_runtime.framework.core.security import ResourceRef

router = APIRouter(tags=["Conversation & Runs"])


def _compute_context_budget_snapshot(runtime, store, thread_id: str, snapshot: dict, visible_specs) -> dict:
    budget: ContextBudget = getattr(runtime, "budget", None) or ContextBudget()
    system_prompt = getattr(runtime, "system_prompt", "") or ""
    wire_overhead = model_step_options(getattr(runtime, "model", None), visible_specs).wire_overhead()
    fixed_tokens = _msg_tokens(Message("system", system_prompt.strip())) + wire_overhead
    history_budget = budget.history_budget(fixed_tokens)
    trigger_tokens = int(history_budget * budget.compact_trigger_ratio)

    summary_text = str((snapshot.get("summary") or {}).get("text") or "")
    cursor = int((snapshot.get("summary") or {}).get("covered_up_to_msg_id") or 0)
    summary_tokens = estimate_tokens(summary_text) if summary_text.strip() else 0
    active_messages = store.list_messages(thread_id, cursor) if thread_id else []
    active_tokens = sum(_msg_tokens(m) for m in active_messages)
    history_used_tokens = summary_tokens + active_tokens
    return {
        "max_window_tokens": budget.max_window_tokens,
        "max_input_tokens": budget.max_input_tokens,
        "fixed_tokens": fixed_tokens,
        "history_budget": history_budget,
        "compact_trigger_tokens": trigger_tokens,
        "compact_trigger_ratio": budget.compact_trigger_ratio,
        "summary_tokens": summary_tokens,
        "active_tokens": active_tokens,
        "history_used_tokens": history_used_tokens,
        "total_prompt_tokens_est": fixed_tokens + history_used_tokens,
    }


@router.get("/state", summary="获取会话 Trace 瀑布图、摘要游标、工作区文件与事件日志快照")
async def runtime_state(req: Request, thread_id: str = "", trace_id: str = ""):
    scope = await caller_scope_async(req)
    runtime, store, obs = req.app.state.runtime, req.app.state.store, req.app.state.obs
    try:
        snapshot = await asyncio.to_thread(
            store.get_thread_state_snapshot,
            scope,
            thread_id,
            trace_id,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc

    resolved_tid = snapshot.get("thread_id") or thread_id
    active_run = (
        await asyncio.to_thread(runtime.run_service.get_active_run_for_thread, scope, resolved_tid)
        if resolved_tid
        else None
    )
    logs = await obs.trace_logs(snapshot["trace_id"]) if (snapshot.get("trace_id") and hasattr(obs, "trace_logs")) else []

    registry = getattr(runtime, "registry", None)
    if registry is not None:
        probe_ctx = ExecutionContext(
            trace_id=snapshot.get("trace_id") or "state",
            thread_id=resolved_tid or "state",
            request_id="state",
            auth_scope=scope,
        )
        visible_specs = await filter_visible_tools(
            registry,
            probe_ctx,
            access_controller=getattr(runtime, "access_controller", None),
            include_subagents=True,
        )
    else:
        visible_specs = []

    context_budget = await asyncio.to_thread(
        _compute_context_budget_snapshot,
        runtime,
        store,
        resolved_tid,
        snapshot,
        visible_specs,
    )
    return {
        **snapshot,
        "context_budget": context_budget,
        "active_run": asdict(active_run) if active_run else None,
        "loki_logs": logs,
    }


@router.get("/outputs/{ref_id}", summary="分页读取当前用户有权访问的 MinIO OSS 大工具输出工件")
async def read_output_artifact(ref_id: str, req: Request, offset: int = 0, limit: int = 4000):
    scope = await caller_scope_async(req)
    await require_access_async(req, scope, "artifact:read", ResourceRef("artifact", id=ref_id, owner_id=scope.user_id))
    ctx = ExecutionContext(trace_id="artifact", thread_id="artifact", request_id="artifact", auth_scope=scope)
    page, err = await asyncio.to_thread(
        req.app.state.store.read_tool_output_page, ctx, ref_id, offset=offset, limit=limit
    )
    if err:
        raise HTTPException(404, err)
    return {"ref_id": ref_id, "offset": offset, "content": page}
