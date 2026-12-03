"""Native asynchronous agent loop (ZERO raw SQL — storage-agnostic core engine)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import time
from typing import Any, Optional


from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.context.session_request import prepare_session_request
from agent_runtime.framework.core.config import log_event, open_span_async, persist_span, read_spans, uid
from agent_runtime.framework.core.contracts import (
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
    access_controller: Optional[Any] = None,
):
    """Assemble a PG-backed agent turn with durable tool results."""
    mw = middlewares or MiddlewareChain()
    compactor = compactor or SessionCompactor(store, model, budget or ContextBudget())

    async def run(ctx: ExecutionContext, *, resume=False):
        counts = {}
        messages = []
        step = 0
        fixed_tokens = estimate_tokens(system_prompt) + 4
        ctx.attachment_hashes = await asyncio.to_thread(store.latest_attachment_hashes, ctx.thread_id)
        if resume:
            turn = await asyncio.to_thread(store.list_turn_messages, ctx.thread_id, ctx.trace_id)
            user = next((m for m in turn if m.role == "user"), None)
            if user is not None:
                ctx.attachment_hashes.update(user.metadata.get("attachment_hashes", {}))
            assistants = [m for m in turn if m.role == "assistant"]
            if not assistants:
                raise ValueError("找不到已持久化的待审批工具调用")
            message = assistants[-1]
            if not message.tool_calls:
                return {"messages": messages, "step": step, "final_answer": message.content}
            step = int(message.metadata.get("model_step", len(assistants)))
            completed = {m.tool_call_id for m in turn if m.role == "tool" and m.msg_id > message.msg_id}
        else:
            message = None
            completed = set()

        async def generate(step_num, retry, already_retried):
            nonlocal fixed_tokens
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

            model_cfg = getattr(model, "config", None)
            mode_name = getattr(model_cfg, "effective", "custom")
            model_name = ctx.model_name or getattr(model_cfg, "model", type(model).__name__)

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
            messages.append(asdict(msg))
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
            for call in high_risk:
                try:
                    result = await gateway.execute_one(call, ctx, counts)
                except ApprovalRequired as pause:
                    return [asdict(pause.ticket)]
                await save_result(result)
                result.raise_for_write_failure()
            completed.clear()
            return []

        final, tickets, step = await run_model_tool_loop(
            ctx, generate, dispatch, step=step, pending=message
        )
        result = {"messages": messages, "step": step, "fixed_tokens": fixed_tokens}
        if tickets:
            return {**result, "__interrupt__": tickets}
        async with open_span_async(obs, trace_id=ctx.trace_id, operation_name="after_agent",
                                   parent_span_id=ctx.parent_span_id):
            compactor.schedule(ctx, fixed_tokens)
            await mw.run_after_turn(final.content, ctx)
        log_event(obs, "turn_done", ctx.trace_id, ctx.thread_id)
        return {**result, "final_answer": final.content}
    return run


@asynccontextmanager
async def trace_phase(store, ctx, start_ms, *, obs=None, is_resume=False):
    """Observe a phase without owning its execution or return value."""
    trace = ctx.trace_id
    root_id = f"{trace}_root"
    phase_start = int(time.time() * 1000) if is_resume else start_ms
    existing = await asyncio.to_thread(read_spans, store, trace) if is_resume else []
    prev_root = next((span for span in existing or () if span.span_id == root_id), None)
    if prev_root is not None:
        wait_start = prev_root.start_ms + max(1, prev_root.duration_ms)
        if phase_start > wait_start:
            await persist_span(store, SpanRecord(
                trace, uid("sp")[:13], root_id, "agent-runtime", "approval_wait",
                wait_start, phase_start - wait_start, "ok",
            ))

    phase = SpanRecord(trace, uid("sp") if is_resume else root_id,
                       root_id if is_resume else None, "agent-runtime",
                       "approval_resume" if is_resume else "chat", phase_start, 0)
    try:
        async with open_span_async(
            obs, trace_id=trace, operation_name=phase.operation_name,
            span_id=phase.span_id, parent_span_id=phase.parent_span_id, start_ms=phase_start,
        ) as observed:
            if observed is not None:
                phase = observed
            try:
                yield phase
            except asyncio.CancelledError:
                phase.status = "cancelled"
                raise
            except BaseException:
                phase.status = "error"
                raise
            finally:
                if observed is None:
                    phase.duration_ms = max(1, int(time.time() * 1000) - phase_start)
                    await persist_span(store, phase)
    finally:
        if is_resume and existing is not None:
            root_start = prev_root.start_ms if prev_root is not None else start_ms
            await persist_span(store, SpanRecord(
                trace, root_id, None, "agent-runtime", "chat", root_start,
                max(1, int(time.time() * 1000) - root_start), phase.status,
            ))
