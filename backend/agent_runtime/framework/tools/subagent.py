"""Agent as Tool: lightweight read-only Sub-Agent runner sharing core Harness primitives.

Kept intentionally outside LangGraph's checkpointer so ephemeral read-only sub-agents
never bloat checkpoint storage while reusing the exact same `filter_visible_tools`,
`assemble_before_model`, `MiddlewareChain`, `run_bounded_model_step`, `tool_result_to_message`,
and `ToolGateway` invariants as the main workflow.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from agent_runtime.framework.context.memory import ContextBudget, assemble_before_model
from agent_runtime.framework.core.config import open_span_async
from agent_runtime.framework.core.contracts import ExecutionContext, Message, RiskLevel
from agent_runtime.framework.core.model_step import (
    filter_visible_tools,
    model_step_options,
    run_bounded_model_step,
    tool_result_to_message,
)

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

    active_budget = profile.budget or budget or ContextBudget()
    mw = getattr(tool_gateway, "middlewares", None)
    access_controller = getattr(tool_gateway, "access_controller", None)
    effective_model = (
        profile.model_name
        or getattr(getattr(model_client, "config", None), "model", "")
        or parent_ctx.model_name
        or "default"
    )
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
        if mw is not None:
            private_msgs, _ = await mw.prepare_turn_messages(private_msgs, sub_ctx)
        goal_text = (private_msgs[0].content or "").strip()
        loop_counts: Dict[str, int] = {}
        final_answer = ""
        steps_used = 0
        tool_retry_step = None

        for step_idx in range(profile.max_steps):
            steps_used = step_idx + 1
            visible_specs = await filter_visible_tools(
                tool_gateway.registry,
                sub_ctx,
                access_controller=access_controller,
                include_subagents=False,
            )
            is_final_step = step_idx >= profile.max_steps - 1
            options = model_step_options(
                model_client,
                visible_specs,
                final_notice=_SUBAGENT_FINAL_NOTICE if is_final_step else "",
                retry=tool_retry_step == step_idx,
            )
            extra_contexts = (
                await mw.run_extra_context(goal_text, sub_ctx)
                if (mw is not None and goal_text)
                else []
            )
            assembled, _ = assemble_before_model(
                system_prompt=sys_prompt,
                summary_text="",
                recent_messages=private_msgs,
                extra_contexts=extra_contexts,
                budget=active_budget,
                wire_overhead=options.wire_overhead(),
            )
            if mw is not None:
                await mw.run_on_before_model(assembled, sub_ctx)

            resp = await run_bounded_model_step(
                model=model_client,
                messages=options.apply_notice(assembled),
                options=options,
                ctx=sub_ctx,
                step=steps_used,
                max_steps=profile.max_steps,
                already_retried=tool_retry_step is not None,
                mw=mw,
                final_fallback=_SUBAGENT_FALLBACK,
            )
            if resp is None:
                tool_retry_step = steps_used
                continue

            private_msgs.append(resp)
            if not resp.tool_calls or is_final_step:
                final_answer = (resp.content or "").strip() or _SUBAGENT_FALLBACK
                break

            results = await tool_gateway.execute_batch(
                resp.tool_calls,
                sub_ctx,
                loop_counts=loop_counts,
            )
            private_msgs.extend(tool_result_to_message(res) for res in results)
        else:
            final_answer = _SUBAGENT_FALLBACK

        if sub_span is not None:
            sub_span.attributes.update({"steps": steps_used, "reply_chars": len(final_answer)})
        if hasattr(obs, "log_event"):
            obs.log_event(
                "subagent_done",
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
    tool_spec_cls: Any,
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
        tool_spec_cls(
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
