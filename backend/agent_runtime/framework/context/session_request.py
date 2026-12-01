"""Prepare the messages and tool definitions for one main-agent model request."""

from __future__ import annotations

from dataclasses import replace

from agent_runtime.framework.core.contracts import estimate_tokens
from agent_runtime.framework.core.model_step import filter_visible_tools, model_step_options


async def prepare_session_request(
    ctx, pending, *, registry, access_controller, model, compactor, mw, system_prompt,
    final_notice="", retry=False,
):
    """Assemble the exact model input from scoped tools, stored history and pending messages."""
    specs = await filter_visible_tools(
        registry,
        ctx,
        access_controller=access_controller,
        include_subagents=True,
    )

    options = model_step_options(model, specs, final_notice=final_notice, retry=retry)
    wire_overhead = options.wire_overhead()
    summary, cursor, history = await compactor.load(ctx.thread_id)
    recent = list(history) + list(pending)
    latest_user_text = ""
    last_user_idx = next(
        (i for i in range(len(recent) - 1, -1, -1) if recent[i].role == "user"),
        None,
    )
    if last_user_idx is not None:
        raw_user = recent[last_user_idx].content or ""
        transformed = await mw.run_transform_user_input(raw_user, ctx)
        if transformed != raw_user:
            recent[last_user_idx] = replace(recent[last_user_idx], content=transformed)
        latest_user_text = (recent[last_user_idx].content or "").strip()
    extra_contexts = (
        await mw.run_extra_context(latest_user_text, ctx) if latest_user_text else []
    )
    inputs, bm_stats = await compactor.prepare(
        ctx,
        system_prompt=system_prompt,
        wire_overhead=wire_overhead,
        summary=summary,
        cursor=cursor,
        recent=recent,
        extras=extra_contexts,
    )
    await mw.run_on_before_model(inputs, ctx)
    return options.apply_notice(inputs), options, bm_stats, estimate_tokens(system_prompt) + 4 + wire_overhead
