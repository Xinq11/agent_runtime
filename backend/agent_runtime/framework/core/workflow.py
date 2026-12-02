"""Unified LangGraph StateGraph workflow (ZERO raw SQL — storage-agnostic core engine)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import time
from typing import Any, Callable, Dict, Optional

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.context.session_request import prepare_session_request
from agent_runtime.framework.core.config import open_span_async, uid, unpack_message
from agent_runtime.framework.core.contracts import (
    AuthScope,
    ExecutionContext,
    Message,
    RiskLevel,
    SpanRecord,
    estimate_tokens,
)
from agent_runtime.framework.core.middleware import MiddlewareChain
from agent_runtime.framework.core.model_step import run_bounded_model_step, tool_result_to_message
from agent_runtime.framework.core.security import get_policy_rev

DEFAULT_SYSTEM_PROMPT = (
    "你是通用智能助手。必要时先调用工具核实事实再作答。"
    "需要生成文档、报表或结构化文件时，可使用内置 write/read 工具读写工作区文件；"
    "涉及外部业务系统写入必须通过对应工具执行。"
)
_FINAL_STEP_CONVERGENCE_NOTICE = (
    "\n\n[运行时提示：已达本轮工具调用步数上限，当前已禁止继续调用工具。"
    "请严禁输出任何工具调用或 DSML 标记，直接基于以上已获取的数据汇总给出最终中文答复；"
    "若部分分页数据未读完，请基于已有内容作答并如实注明覆盖范围。]"
)


def run_context(
    state: Dict[str, Any],
    *,
    on_event: Optional[Any] = None,
    cancel_checker: Optional[Callable[[str], bool]] = None,
    access_controller: Optional[Any] = None,
) -> ExecutionContext:
    rid = str(state.get("run_id") or "")
    raw_scope = state["scope"]
    scope = AuthScope(**{k: v for k, v in raw_scope.items() if k in AuthScope.__dataclass_fields__})
    policy_rev = (
        get_policy_rev(access_controller, scope)
        if access_controller is not None
        else int(state.get("policy_rev", 1))
    )
    return ExecutionContext(
        trace_id=state["trace_id"],
        thread_id=state["thread_id"],
        request_id=state["request_id"],
        run_id=rid,
        auth_scope=scope,
        policy_rev=policy_rev,
        on_event=on_event,
        parent_span_id=state["trace_id"] + "_root",
        is_cancelled=(lambda: cancel_checker(rid)) if (cancel_checker and rid) else None,
    )


def build_agent_graph(
    *,
    store: Any,
    obs: Any,
    model: Any,
    gateway: Any,
    checkpointer: Optional[Any] = None,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    middlewares: Optional[MiddlewareChain] = None,
    budget: Optional[ContextBudget] = None,
    compactor: Optional[SessionCompactor] = None,
    max_steps: int = 8,
    on_event: Optional[Any] = None,
    cancel_checker: Optional[Callable[[str], bool]] = None,
    access_controller: Optional[Any] = None,
):
    """Build and compile the single unified LangGraph StateGraph used everywhere."""
    mw = middlewares or MiddlewareChain()
    compactor = compactor or SessionCompactor(store, model, budget or ContextBudget())

    def _guard_cancel(ctx: ExecutionContext) -> None:
        if ctx.check_cancelled():
            raise asyncio.CancelledError("Run cancelled by user")

    async def generation(state: Dict[str, Any]) -> Dict[str, Any]:
        ctx = run_context(
            state,
            on_event=on_event,
            cancel_checker=cancel_checker,
            access_controller=access_controller,
        )
        _guard_cancel(ctx)
        persisted_count = int(state.get("persisted_count", 0))
        pending = [unpack_message(m) for m in state["messages"][persisted_count:]]

        async with open_span_async(
            obs,
            trace_id=ctx.trace_id,
            operation_name="before_model",
            parent_span_id=ctx.parent_span_id,
        ) as bm_sp:
            is_final_step = state["step"] >= max_steps - 1
            inputs, options, bm_stats, fixed_tokens = await prepare_session_request(
                ctx, pending, registry=gateway.registry, access_controller=access_controller,
                model=model, compactor=compactor, mw=mw, system_prompt=system_prompt,
                final_notice=_FINAL_STEP_CONVERGENCE_NOTICE if is_final_step else "",
                retry=state.get("tool_retry_step") == state["step"],
            )
            if bm_sp is not None:
                bm_sp.attributes.update(
                    {
                        "input_tokens_est": bm_stats.get("input_tokens_est", 0),
                        "kept_messages": bm_stats.get("kept_messages", 0),
                        "dropped_messages": bm_stats.get("dropped_messages", 0),
                        "extra_context_blocks": bm_stats.get("extra_context_blocks", 0),
                        "extra_context_truncated": bm_stats.get("extra_context_truncated", False),
                        "summary_cursor": bm_stats["summary_cursor"],
                        "emergency": bm_stats["emergency"],
                    }
                )

        _guard_cancel(ctx)
        step_num = state["step"] + 1
        model_cfg = getattr(model, "config", None)
        mode_name = getattr(model_cfg, "effective", "deepseek") if model_cfg else "deepseek"
        model_name = getattr(model_cfg, "model", "deepseek-chat") if model_cfg else "deepseek-chat"

        async with open_span_async(
            obs,
            trace_id=ctx.trace_id,
            operation_name=f"model#{step_num}",
            parent_span_id=ctx.parent_span_id,
            attributes={"mode": mode_name, "model": model_name, "step": step_num,
                        "input_tokens_est": bm_stats["input_tokens_est"]},
        ) as m_sp:
            try:
                msg = await run_bounded_model_step(
                    model=model,
                    messages=inputs,
                    options=options,
                    ctx=ctx,
                    step=step_num,
                    max_steps=max_steps,
                    already_retried="tool_retry_step" in state,
                    mw=mw,
                    final_fallback="已达到本轮工具调用步数上限，请基于已有内容继续或缩小查询范围。",
                )
            finally:
                if ctx.prompt_tokens is not None and m_sp is not None:
                    m_sp.attributes["input_tokens_actual"] = ctx.prompt_tokens
                    m_sp.attributes["input_tokens_delta"] = ctx.prompt_tokens - bm_stats["input_tokens_est"]
            if msg is None:
                if m_sp is not None:
                    m_sp.attributes["retry_reason"] = "truncated_tool_request"
                return {**state, "step": step_num, "tool_retry_step": step_num}
            if m_sp is not None:
                m_sp.attributes.update(
                    {
                        "tool_calls": [c.name for c in msg.tool_calls],
                        "reply_chars": len(msg.content or ""),
                        "final_step_guard": is_final_step,
                    }
                )

        obs.log_event(
            "llm_done",
            ctx.trace_id,
            ctx.thread_id,
            step=step_num,
            model=model_name,
            tool_calls=[c.name for c in msg.tool_calls],
        )
        return {
            **state,
            "step": step_num,
            "fixed_tokens": fixed_tokens,
            "messages": [*state["messages"], asdict(msg)],
        }

    async def tools_node(state: Dict[str, Any]) -> Dict[str, Any]:
        ctx = run_context(
            state,
            on_event=on_event,
            cancel_checker=cancel_checker,
            access_controller=access_controller,
        )
        counts = dict(state["counts"])
        last_asst = unpack_message(state["messages"][-1])
        persisted_count = int(state.get("persisted_count", 0))
        done_by_id: Dict[str, Message] = {
            m["tool_call_id"]: unpack_message(m) for m in (state.get("step_tool_results") or [])
        }
        remaining = [tc for tc in last_asst.tool_calls if tc.id not in done_by_id]

        def _is_high_risk(tc: Any) -> bool:
            sp = gateway.registry.get(tc.name)
            return bool(sp and sp.risk_level == RiskLevel.HIGH_RISK)

        # Checkpoint completed non-HIGH_RISK prefixes and isolate each HIGH_RISK call in its own
        # LangGraph superstep so: (1) resumed interrupts never re-run finished READ/subagent tools,
        # and (2) multiple HIGH_RISK calls in one batch never suffer interrupt-index shifts.
        if remaining and _is_high_risk(remaining[0]):
            current_slice = [remaining[0]]
        else:
            current_slice = []
            for tc in remaining:
                if _is_high_risk(tc):
                    break
                current_slice.append(tc)

        partial_results = []
        try:
            _guard_cancel(ctx)
            results = (
                await gateway.execute_batch(
                    current_slice, ctx, counts, completed_sink=partial_results
                )
                if current_slice
                else []
            )
            _guard_cancel(ctx)
        except asyncio.CancelledError:
            for r in partial_results:
                done_by_id[r.tool_call_id] = tool_result_to_message(r)
            if done_by_id:
                aborted_tool_msgs = [
                    done_by_id[tc.id]
                    if tc.id in done_by_id
                    else Message(
                        "tool",
                        "[cancelled] 工具执行已中止",
                        tool_call_id=tc.id,
                        name=tc.name,
                        metadata={"ok": False, "cancelled": True},
                    )
                    for tc in last_asst.tool_calls
                ]
                unpersisted_objs = [
                    unpack_message(m) for m in state["messages"][persisted_count:]
                ] + aborted_tool_msgs
                await asyncio.shield(
                    asyncio.to_thread(
                        store.save_turn_messages,
                        ctx.thread_id,
                        ctx.trace_id,
                        unpersisted_objs,
                        step_key=f"tools:{state['step']}:aborted",
                    )
                )
            raise

        for r in results:
            done_by_id[r.tool_call_id] = tool_result_to_message(r)

        if len(done_by_id) < len(last_asst.tool_calls):
            step_results = [
                asdict(done_by_id[tc.id]) for tc in last_asst.tool_calls if tc.id in done_by_id
            ]
            return {
                **state,
                "counts": counts,
                "step_tool_results": step_results,
            }

        tool_msgs_obj = [done_by_id[tc.id] for tc in last_asst.tool_calls]
        new_state_msgs = state["messages"] + [asdict(m) for m in tool_msgs_obj]
        unpersisted_objs = [unpack_message(m) for m in new_state_msgs[persisted_count:]]
        await asyncio.to_thread(
            store.save_turn_messages,
            ctx.thread_id,
            ctx.trace_id,
            unpersisted_objs,
            step_key=f"tools:{state['step']}",
        )
        return {
            **state,
            "messages": new_state_msgs,
            "counts": counts,
            "step_tool_results": [],
            "persisted_count": len(new_state_msgs),
        }

    async def finish(state: Dict[str, Any]) -> Dict[str, Any]:
        ctx = run_context(
            state,
            on_event=on_event,
            cancel_checker=cancel_checker,
            access_controller=access_controller,
        )
        _guard_cancel(ctx)
        async with open_span_async(
            obs,
            trace_id=ctx.trace_id,
            operation_name="after_agent",
            parent_span_id=ctx.parent_span_id,
        ):
            persisted_count = int(state.get("persisted_count", 0))
            remaining_msgs = [unpack_message(m) for m in state["messages"][persisted_count:]]
            if remaining_msgs:
                await asyncio.to_thread(
                    store.save_turn_messages,
                    ctx.thread_id,
                    ctx.trace_id,
                    remaining_msgs,
                    step_key="finish",
                )
            compactor.schedule(ctx, state.get("fixed_tokens", estimate_tokens(system_prompt) + 4))

        final_answer = state["messages"][-1]["content"] if state["messages"] else ""
        await mw.run_after_turn(final_answer, ctx)
        obs.log_event("turn_done", ctx.trace_id, ctx.thread_id)
        return {**state, "final_answer": final_answer, "persisted_count": len(state["messages"])}

    graph = StateGraph(dict)
    graph.add_node("model", generation)
    graph.add_node("tools", tools_node)
    graph.add_node("finish", finish)
    graph.add_edge(START, "model")
    def after_generation(state):
        if state.get("tool_retry_step") == state["step"]:
            return "model"
        return "tools" if state["messages"][-1].get("tool_calls") else "finish"

    def after_tools(state):
        return "tools" if state.get("step_tool_results") else "model"

    graph.add_conditional_edges("model", after_generation, {name: name for name in ("model", "tools", "finish")})
    graph.add_conditional_edges("tools", after_tools, {"tools": "tools", "model": "model"})
    graph.add_edge("finish", END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())


async def invoke_phase(
    graph: Any,
    store: Any,
    payload: Any,
    cfg: dict,
    trace: str,
    start_ms: int,
    *,
    obs: Optional[Any] = None,
    is_resume: bool = False,
) -> dict:
    """Run one graph invocation phase wrapped in unified span instrumentation."""
    root_id = f"{trace}_root"
    if not is_resume:
        async with open_span_async(
            obs,
            trace_id=trace,
            operation_name="chat",
            span_id=root_id,
            start_ms=start_ms,
        ) as root_sp:
            if root_sp is not None:
                result = await graph.ainvoke(payload, cfg)
                root_sp.status = "paused" if result.get("__interrupt__") else "ok"
                return result
            # Fallback when `obs` is omitted in lightweight callers
            root = SpanRecord(trace, root_id, None, "agent-runtime", "chat", start_ms, 0)
            try:
                result = await graph.ainvoke(payload, cfg)
                root.status = "paused" if result.get("__interrupt__") else "ok"
                return result
            except asyncio.CancelledError:
                root.status = "cancelled"
                raise
            except BaseException:
                root.status = "error"
                raise
            finally:
                root.duration_ms = max(1, int(time.time() * 1000) - start_ms)
                await asyncio.to_thread(store.save_span, root)

    # Approval resume phase: record human-wait interval separately so `gapRow` never counts
    # human review time as scheduling overhead, and update root span status cleanly.
    resume_ms = int(time.time() * 1000)
    prev_root: Optional[SpanRecord] = None
    if hasattr(store, "list_spans"):
        existing = await asyncio.to_thread(store.list_spans, trace)
        prev_root = next((s for s in existing if s.span_id == root_id), None)
        if prev_root is not None:
            wait_start = prev_root.start_ms + max(1, prev_root.duration_ms)
            if resume_ms > wait_start:
                wait_sp = SpanRecord(
                    trace,
                    uid("sp")[:13],
                    root_id,
                    "agent-runtime",
                    "approval_wait",
                    wait_start,
                    resume_ms - wait_start,
                    "ok",
                )
                await asyncio.to_thread(store.save_span, wait_sp)

    terminal_status = "error"
    try:
        async with open_span_async(
            obs,
            trace_id=trace,
            operation_name="approval_resume",
            parent_span_id=root_id,
            start_ms=resume_ms,
        ) as res_sp:
            result = await graph.ainvoke(payload, cfg)
            terminal_status = "paused" if result.get("__interrupt__") else "ok"
            if res_sp is not None:
                res_sp.status = terminal_status
            return result
    except asyncio.CancelledError:
        terminal_status = "cancelled"
        raise
    finally:
        end_ms = int(time.time() * 1000)
        root_start = prev_root.start_ms if prev_root is not None else start_ms
        updated_root = SpanRecord(
            trace,
            root_id,
            None,
            "agent-runtime",
            "chat",
            root_start,
            max(1, end_ms - root_start),
            terminal_status,
        )
        await asyncio.to_thread(store.save_span, updated_root)


def graph_config(checkpoint_id: str, *, max_steps: Optional[int] = None) -> dict:
    """Build LangGraph configurable dict keyed by `run_id` so cancelled interrupts never block new turns."""
    steps = max(1, int(max_steps)) if max_steps is not None else 15
    return {"configurable": {"thread_id": checkpoint_id}, "recursion_limit": max(64, 2 * steps + 10)}


def extract_interrupt_tickets(raw_interrupts: Any) -> list:
    return [getattr(item, "value", item) for item in (raw_interrupts or [])]


def pending_tickets(snapshot: Any) -> list:
    return [i.value for task in getattr(snapshot, "tasks", []) for i in getattr(task, "interrupts", [])]
