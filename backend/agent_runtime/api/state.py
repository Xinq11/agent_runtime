"""Thread Trace waterfall, summary cursor, workspace files, context budget, and event log snapshot route."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import logging

from fastapi import APIRouter, HTTPException, Request

from agent_runtime.api.deps import caller_scope_async, require_access_async, visible_files
from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.core.contracts import ExecutionContext
from agent_runtime.framework.core.model_step import filter_visible_tools, model_step_options
from agent_runtime.framework.core.security import AccessControlError, AuthorizationError, ResourceRef, enforce_check
from agent_runtime.framework.core.security.models import workspace_resource

router = APIRouter(tags=["Conversation & Runs"])


async def _compute_context_budget_snapshot(runtime, store, thread_id: str, snapshot: dict, visible_specs, active_trace_id=None) -> dict:
    budget: ContextBudget = getattr(runtime, "budget", None) or ContextBudget()
    compactor = getattr(runtime, "compactor", None) or SessionCompactor(
        store, getattr(runtime, "model", None), budget
    )
    system_prompt = getattr(runtime, "system_prompt", "") or ""
    wire_overhead = model_step_options(getattr(runtime, "model", None), visible_specs).wire_overhead()
    summary_info = snapshot.get("summary") or {}
    return await compactor.budget_snapshot(
        thread_id,
        system_prompt=system_prompt,
        wire_overhead=wire_overhead,
        summary_text=str(summary_info.get("text") or ""),
        active_trace_id=active_trace_id,
        cursor=int(summary_info.get("covered_up_to_msg_id") or 0),
    )


@router.get("/state", summary="获取会话 Trace 瀑布图、摘要游标、工作区文件与事件日志快照")
async def runtime_state(req: Request, thread_id: str = "", trace_id: str = "", request_id: str = ""):
    scope = await caller_scope_async(req)
    runtime = req.app.state.runtime
    store, obs = runtime.store, runtime.obs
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
    if thread_id and request_id and thread_id == resolved_tid:
        snapshot["requested_run_id"] = await asyncio.to_thread(
            store.find_request_run_id, scope.user_id, thread_id, request_id
        )
    files = snapshot.get("workspace_files", [])
    if files:
        try:
            await enforce_check(runtime.access_controller, scope, "artifact:read",
                                workspace_resource(resolved_tid, resolved_tid))
        except AuthorizationError:
            snapshot["workspace_files"] = []
        except AccessControlError as exc:
            raise HTTPException(503, str(exc)) from exc
        else:
            snapshot["workspace_files"] = await visible_files(req, scope, resolved_tid, files)
    active_run = (
        await asyncio.to_thread(runtime.run_service.get_active_run_for_thread, scope, resolved_tid)
        if resolved_tid
        else None
    )
    logs = []
    if snapshot.get("trace_id") and hasattr(obs, "trace_logs"):
        try:
            logs = await obs.trace_logs(snapshot["trace_id"], resolved_tid)
        except Exception:
            logging.getLogger(__name__).exception("Could not read events for trace %s", snapshot["trace_id"])

    registry = getattr(runtime, "registry", None)
    if registry is not None:
        try:
            visible_specs = await filter_visible_tools(
                registry,
                scope,
                access_controller=getattr(runtime, "access_controller", None),
                include_subagents=True,
            )
        except AccessControlError as exc:
            raise HTTPException(503, str(exc)) from exc
    else:
        visible_specs = []

    context_budget = await _compute_context_budget_snapshot(
        runtime,
        store,
        resolved_tid,
        snapshot,
        visible_specs,
        active_run.trace_id if active_run else None,
    )
    return {
        **snapshot,
        "context_budget": context_budget,
        "active_run": asdict(active_run) if active_run else None,
        "events": logs,
    }


@router.get("/outputs/{ref_id}", summary="分页读取当前用户有权访问的 本地大工具输出工件")
async def read_output_artifact(ref_id: str, req: Request, offset: int = 0, limit: int = 4000):
    scope = await caller_scope_async(req)
    await require_access_async(req, scope, "artifact:read", ResourceRef("artifact", id=ref_id, owner_id=scope.user_id))
    ctx = ExecutionContext(trace_id="artifact", thread_id="artifact", request_id="artifact", auth_scope=scope)
    page, err = await asyncio.to_thread(
        req.app.state.runtime.store.read_tool_output_page, ctx, ref_id, offset=offset, limit=limit
    )
    if err:
        raise HTTPException(404, err)
    return {"ref_id": ref_id, "offset": offset, "content": page}
