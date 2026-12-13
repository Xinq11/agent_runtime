"""Register read-only sub-agents as tools running the shared model/tool loop."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from agent_runtime.framework.context.memory import ContextBudget, assemble_before_model
from agent_runtime.framework.core.config import log_event, open_span_async
from agent_runtime.framework.core.contracts import ExecutionContext, Message, RiskLevel
from agent_runtime.framework.core.model_step import (
    filter_visible_tools,
    model_step_options,
    run_bounded_model_step,
    run_model_tool_loop,
    tool_result_to_message,
)
from agent_runtime.framework.tools.registry import ToolSpec

_SUBAGENT_FINAL_NOTICE = "\n\n[运行时提示：子任务已达步数上限，请禁止再调用工具，直接汇总已有结论。]"
_SUBAGENT_FALLBACK = "[SUBAGENT_MAX_STEPS] 子任务已达步数上限，请基于已有部分结论汇报。"


@dataclass(frozen=True)
class SubAgentProfile:
    """The parent calls `call_<subagent_name>`; events use the bare name as the role."""

    subagent_name: str
    description: str
    system_prompt: str
    allowed_tools: Tuple[str, ...]
    model_name: Optional[str] = None
    max_steps: int = 4
    timeout_sec: float = 12.0
    budget: Optional[ContextBudget] = None

    def __post_init__(self) -> None:
        if not isinstance(self.subagent_name, str) or not self.subagent_name.strip():
            raise ValueError("subagent_name must be a non-empty string")


async def run_readonly_subagent(
    *,
    profile: SubAgentProfile,
    goal: str,
    parent_ctx: ExecutionContext,
    model_client: Any,
    tool_gateway: Any,
    obs: Any,
    budget: Optional[ContextBudget] = None,
) -> str:
    """Execute a read-only sub-agent in an isolated, budget-bounded context."""
    if parent_ctx.depth >= parent_ctx.max_depth:
        return "[ERROR] 已达最大子 Agent 嵌套深度 (max_depth=1)，禁止继续派发子 Agent。"

    effective_model = (
        profile.model_name
        or parent_ctx.model_name
        or getattr(getattr(model_client, "config", None), "model", "")
        or "default"
    )
    active_budget = (
        profile.budget
        or (ContextBudget.for_model(profile.model_name) if profile.model_name else None)
        or budget
        or ContextBudget()
    )
    mw = getattr(tool_gateway, "middlewares", None)
    access_controller = getattr(tool_gateway, "access_controller", None)
    sys_prompt = (
        f"{profile.system_prompt}\n"
        "约束：你处于只读调研模式，只输出最终结论、关键数字和出处，勿输出冗长试错过程。"
    )

    async with open_span_async(
        obs,
        trace_id=parent_ctx.trace_id,
        operation_name=f"subagent:{profile.subagent_name}",
        parent_span_id=parent_ctx.parent_span_id,
        attributes={"role": profile.subagent_name, "model": effective_model},
    ) as sub_span:
        sub_ctx = parent_ctx.derive_subagent(
            agent_name=profile.subagent_name,
            allowed_tools=profile.allowed_tools,
            parent_span_id=sub_span.span_id if sub_span else parent_ctx.parent_span_id or "",
            model_name=profile.model_name,
        )
        await parent_ctx.emit(
            "subagent_status",
            {
                "role": profile.subagent_name,
                "tool_call_id": parent_ctx.tool_call_id,
                "phase": "started",
                "goal": goal,
            },
        )

        private_msgs: List[Message] = [Message(role="user", content=goal)]
        loop_counts: Dict[str, int] = {}
        extra_contexts = []
        if mw is not None:
            private_msgs[0].content = await mw.run_transform_user_input(goal, sub_ctx)
            extra_contexts = await mw.run_extra_context(private_msgs[0].content.strip(), sub_ctx)

        async def generate(step, retry, already_retried):
            visible_specs = await filter_visible_tools(
                tool_gateway.registry,
                sub_ctx,
                access_controller=access_controller,
                include_subagents=False,
            )
            budget_hit = sub_ctx.token_budget_exceeded()
            is_final_step = step >= profile.max_steps or budget_hit
            options = model_step_options(
                model_client,
                visible_specs,
                final_notice=_SUBAGENT_FINAL_NOTICE if is_final_step else "",
                retry=retry,
            )
            assembled, sub_stats = assemble_before_model(
                system_prompt=sys_prompt,
                summary_text="",
                recent_messages=private_msgs,
                extra_contexts=extra_contexts,
                budget=active_budget,
                wire_overhead=options.wire_overhead(),
            )
            if mw is not None:
                await mw.run_on_before_model(assembled, sub_ctx)

            msg = await run_bounded_model_step(
                model=model_client,
                messages=options.apply_notice(assembled),
                options=options,
                ctx=sub_ctx,
                step=step,
                max_steps=step if budget_hit else profile.max_steps,
                already_retried=already_retried,
                mw=mw,
                final_fallback=_SUBAGENT_FALLBACK,
            )
            if msg is not None and sub_ctx.prompt_tokens is None:
                from agent_runtime.framework.core.contracts import estimate_tokens

                sub_ctx.record_run_tokens(sub_stats.get("input_tokens_est", 0) + estimate_tokens(msg.content or ""))
            return msg

        async def dispatch(resp, step):
            private_msgs.append(resp)
            results = await tool_gateway.execute_batch(resp.tool_calls, sub_ctx, loop_counts=loop_counts)
            private_msgs.extend(tool_result_to_message(res) for res in results)
            return []

        final, _, steps_used = await run_model_tool_loop(sub_ctx, generate, dispatch)
        final_answer = (final.content or "").strip() or _SUBAGENT_FALLBACK

        if sub_span is not None:
            sub_span.attributes.update({"steps": steps_used, "reply_chars": len(final_answer)})
        log_event(
            obs, "subagent_done",
            parent_ctx.trace_id,
            parent_ctx.thread_id,
            role=profile.subagent_name,
            steps=steps_used,
            chars=len(final_answer),
        )
        await parent_ctx.emit(
            "subagent_status",
            {
                "role": profile.subagent_name,
                "tool_call_id": parent_ctx.tool_call_id,
                "phase": "done",
                "chars": len(final_answer),
            },
        )
        return final_answer


def register_subagent_tool(
    *,
    registry: Any,
    profile: SubAgentProfile,
    model_client: Any,
    tool_gateway: Any,
    obs: Any,
    budget: Optional[ContextBudget] = None,
) -> None:
    """Register a read-only Sub-Agent as a normal Tool on the shared ToolRegistry."""

    async def _handler(args: Dict[str, Any], ctx: ExecutionContext) -> str:
        return await run_readonly_subagent(
            profile=profile,
            goal=str(args["goal"]),
            parent_ctx=ctx,
            model_client=model_client,
            tool_gateway=tool_gateway,
            obs=obs,
            budget=budget,
        )

    registry.register(
        ToolSpec(
            name=f"call_{profile.subagent_name}",
            description=profile.description,
            risk_level=RiskLevel.READ,
            handler=_handler,
            timeout_sec=profile.timeout_sec,
            is_subagent=True,
            parameters_schema={
                "type": "object",
                "properties": {"goal": {"type": "string"}},
                "required": ["goal"],
                "additionalProperties": False,
            },
        )
    )
