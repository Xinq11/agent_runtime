"""Native asynchronous agent loop (ZERO raw SQL — storage-agnostic core engine)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import time
from typing import Any, Callable, Dict, Optional


from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.context.session_request import prepare_session_request
from agent_runtime.framework.core.config import log_event, open_span_async, persist_span, uid
from agent_runtime.framework.core.contracts import (
    AuthScope,
    ExecutionContext,
    RiskLevel,
    SpanRecord,
    WriteReceiptError,
    estimate_tokens,
)
from agent_runtime.framework.core.middleware import MiddlewareChain
from agent_runtime.framework.core.model_step import run_bounded_model_step, run_model_tool_loop, tool_result_to_message
from agent_runtime.framework.tools.gateway import ApprovalRequired

DEFAULT_SYSTEM_PROMPT = (
    "你是通用智能助手。必要时先调用工具核实事实再作答。"
    "需要生成文档、报表或结构化文件时，可使用内置 write/read 工具读写工作区文件；"
    "涉及外部业务系统写入必须通过对应工具执行。"
)
_FINAL_STEP_CONVERGENCE_NOTICE = (
    "\n\n[运行时提示：已达本轮工具调用步数上限，当前已禁止继续调用工具。"
    "请严禁输出任何工具调用，直接基于以上已获取的数据汇总给出最终中文答复；"
    "若部分分页数据未读完，请基于已有内容作答并如实注明覆盖范围。]"
)


def run_context(
    state: Dict[str, Any],
    *,
    on_event: Optional[Any] = None,
    cancel_checker: Optional[Callable[[str], bool]] = None,
) -> ExecutionContext:
    rid = str(state.get("run_id") or "")
    raw_scope = state["scope"]
    scope = AuthScope(**{k: v for k, v in raw_scope.items() if k in AuthScope.__dataclass_fields__})
    return ExecutionContext(
        trace_id=state["trace_id"],
        thread_id=state["thread_id"],
        request_id=state["request_id"],
        run_id=rid,
        auth_scope=scope,
        on_event=on_event,
        parent_span_id=state["trace_id"] + "_root",
        is_cancelled=(lambda: cancel_checker(rid)) if (cancel_checker and rid) else None,
    )


def build_agent_loop(
    *,
    store: Any,
    obs: Any,
    model: Any,
    gateway: Any,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    middlewares: Optional[MiddlewareChain] = None,
    budget: Optional[ContextBudget] = None,
    compactor: Optional[SessionCompactor] = None,
    max_steps: int = 8,
    on_event: Optional[Any] = None,
    cancel_checker: Optional[Callable[[str], bool]] = None,
    access_controller: Optional[Any] = None,
):
    """Assemble a PG-backed agent turn with durable tool results."""
    mw = middlewares or MiddlewareChain()
    compactor = compactor or SessionCompactor(store, model, budget or ContextBudget())

    async def run(state):
        ctx = run_context(state, on_event=on_event, cancel_checker=cancel_checker)
        counts = {}
        ctx.attachment_hashes = await asyncio.to_thread(store.latest_attachment_hashes, ctx.thread_id)
        if state.get("resume"):
            turn = await asyncio.to_thread(store.list_turn_messages, ctx.thread_id, ctx.trace_id)
            user = next((m for m in turn if m.role == "user"), None)
            if user is not None:
                ctx.attachment_hashes.update(user.metadata.get("attachment_hashes", {}))
            assistants = [m for m in turn if m.role == "assistant"]
            if not assistants:
                raise ValueError("找不到已持久化的待审批工具调用")
            message = assistants[-1]
            if not message.tool_calls:
                return {**state, "final_answer": message.content}
            state["step"] = int(message.metadata.get("model_step", len(assistants)))
            completed = {m.tool_call_id for m in turn if m.role == "tool" and m.msg_id > message.msg_id}
        else:
            message = None
            completed = set()

        async def generate(step_num, retry, already_retried):
            async with open_span_async(
                obs,
                trace_id=ctx.trace_id,
                operation_name="before_model",
                parent_span_id=ctx.parent_span_id,
            ) as bm_sp:
                is_final_step = step_num >= max_steps
                inputs, options, bm_stats, fixed_tokens = await prepare_session_request(
                    ctx, [], registry=gateway.registry, access_controller=access_controller,
                    model=model, compactor=compactor, mw=mw, system_prompt=system_prompt,
                    final_notice=_FINAL_STEP_CONVERGENCE_NOTICE if is_final_step else "",
                    retry=retry,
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

            state["fixed_tokens"] = fixed_tokens
            model_cfg = getattr(model, "config", None)
            mode_name = getattr(model_cfg, "effective", "custom")
            model_name = getattr(model_cfg, "model", type(model).__name__)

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
                        already_retried=already_retried,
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
                    return None
                if m_sp is not None:
                    m_sp.attributes.update(
                        {
                            "tool_calls": [c.name for c in msg.tool_calls],
                            "reply_chars": len(msg.content or ""),
                            "final_step_guard": is_final_step,
                        }
                    )

            log_event(
                obs, "llm_done",
                ctx.trace_id,
                ctx.thread_id,
                step=step_num,
                model=model_name,
                tool_calls=[c.name for c in msg.tool_calls],
            )
            msg.metadata["model_step"] = step_num
            await asyncio.to_thread(
                store.save_turn_messages, ctx.thread_id, ctx.trace_id, [msg], step_key=f"model:{step_num}"
            )
            state["messages"].append(asdict(msg))
            return msg

        async def dispatch(message, step):
            ordinary, high_risk = [], []
            for call in message.tool_calls:
                if call.id in completed:
                    continue
                spec = gateway.registry.get(call.name)
                group = high_risk if spec and spec.risk_level == RiskLevel.HIGH_RISK else ordinary
                group.append(call)

            async def save_result(result):
                try:
                    await asyncio.to_thread(store.save_turn_messages, ctx.thread_id, ctx.trace_id,
                                            [tool_result_to_message(result)],
                                            step_key=f"tool:{step}:{result.tool_call_id}")
                except Exception as exc:
                    result.raise_for_write_failure()
                    key = result.metadata.get("op_key")
                    if key and result.ok:
                        raise WriteReceiptError(f"写入回执未能保存，请核对操作 ID {key}。", key) from exc
                    raise

            await gateway.execute_batch(ordinary, ctx, counts, on_result=save_result)
            tickets = []
            for call in high_risk:
                try:
                    result = await gateway.execute_one(call, ctx, counts)
                except ApprovalRequired as pause:
                    tickets.append(asdict(pause.ticket))
                else:
                    await save_result(result)
                    result.raise_for_write_failure()
            completed.clear()
            return tickets[:1]

        final, tickets, step = await run_model_tool_loop(
            ctx, generate, dispatch, step=state["step"], pending=message
        )
        state["step"] = step
        if tickets:
            return {**state, "__interrupt__": tickets}
        async with open_span_async(obs, trace_id=ctx.trace_id, operation_name="after_agent",
                                   parent_span_id=ctx.parent_span_id):
            compactor.schedule(ctx, state.get("fixed_tokens", estimate_tokens(system_prompt) + 4))
            await mw.run_after_turn(final.content, ctx)
        log_event(obs, "turn_done", ctx.trace_id, ctx.thread_id)
        return {**state, "final_answer": final.content}
    return run


async def invoke_phase(
    execute: Any,
    store: Any,
    payload: Any,
    trace: str,
    start_ms: int,
    *,
    obs: Optional[Any] = None,
    is_resume: bool = False,
) -> dict:
    """Record spans for one execution or approval-resume phase."""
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
                result = await execute(payload)
                root_sp.status = "paused" if result.get("__interrupt__") else "ok"
                return result
            # Fallback when `obs` is omitted in lightweight callers
            root = SpanRecord(trace, root_id, None, "agent-runtime", "chat", start_ms, 0)
            try:
                result = await execute(payload)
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
                await persist_span(store, root)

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
                await persist_span(store, wait_sp)

    terminal_status = "error"
    try:
        async with open_span_async(
            obs,
            trace_id=trace,
            operation_name="approval_resume",
            parent_span_id=root_id,
            start_ms=resume_ms,
        ) as res_sp:
            result = await execute(payload)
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
        await persist_span(store, updated_root)
