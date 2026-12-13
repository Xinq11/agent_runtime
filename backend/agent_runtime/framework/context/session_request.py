"""Prepare the messages and tool definitions for one main-agent model request."""

from __future__ import annotations

from agent_runtime.framework.core.contracts import estimate_tokens
from agent_runtime.framework.core.model_step import filter_visible_tools, model_step_options


async def prepare_session_request(
    ctx,
    *,
    registry,
    access_controller,
    model,
    compactor,
    mw,
    system_prompt,
    final_notice="",
    retry=False,
):
    """Assemble the exact model input from scoped tools, stored model-visible history."""
    specs = await filter_visible_tools(
        registry,
        ctx,
        access_controller=access_controller,
        include_subagents=True,
    )

    options = model_step_options(model, specs, final_notice=final_notice, retry=retry)
    wire_overhead = options.wire_overhead()
    summary, cursor, history = await compactor.load(ctx.thread_id)
    if ctx.extra_contexts is None:
        text = next((m.content.strip() for m in reversed(history) if m.role == "user"), "")
        ctx.extra_contexts = await mw.run_extra_context(text, ctx) if text else []
    inputs, bm_stats = await compactor.prepare(
        ctx,
        system_prompt=system_prompt,
        wire_overhead=wire_overhead,
        summary=summary,
        cursor=cursor,
        recent=history,
        extras=ctx.extra_contexts,
    )
    await mw.run_on_before_model(inputs, ctx)
    return options.apply_notice(inputs), options, bm_stats, estimate_tokens(system_prompt) + 4 + wire_overhead
