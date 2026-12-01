"""Shared single-step model invocation & tool-visibility filtering helper.

Reused by both the main LangGraph loop (`workflow.py`) and read-only sub-agents
(`subagent.py`) to keep tool:list enforcement, final-step `tool_choice="none"`
convergence, and DSML cleanup consistent in one place.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import inspect
import json
from typing import Any, List, Optional, Sequence

from agent_runtime.framework.core.contracts import ExecutionContext, Message, estimate_tokens
from agent_runtime.framework.core.security import AuthorizationError, ResourceRef, enforce_check
from agent_runtime.infra.llm.provider import strip_dsml_markup, wire_spec


def supports_tool_choice(model: Any) -> bool:
    gen = getattr(model, "generate", None)
    if gen is None:
        return False
    try:
        sig = inspect.signature(gen)
    except (TypeError, ValueError):
        return False
    if "tool_choice" in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _append_step_notice(messages: Sequence[Message], notice: str) -> List[Message]:
    """Attach a transient instruction to the request, leaving stored messages untouched."""
    out = list(messages)
    if out and out[-1].role == "tool":
        out[-1] = replace(out[-1], content=(out[-1].content or "") + notice)
    else:
        out.append(Message(role="user", content=notice.strip()))
    return out


async def filter_visible_tools(
    registry: Any,
    ctx: ExecutionContext,
    *,
    access_controller: Optional[Any] = None,
    include_subagents: bool = True,
) -> List[Any]:
    """Return tools permitted by scope + AccessController `tool:list` checks."""
    raw_specs = registry.visible_specs(ctx.auth_scope, include_subagents=include_subagents)
    if access_controller is None or not raw_specs:
        return list(raw_specs)
    specs = []
    for sp in raw_specs:
        try:
            await enforce_check(
                access_controller,
                ctx.auth_scope,
                "tool:list",
                ResourceRef(
                    kind="tool",
                    id=sp.name,
                    attrs={"risk_level": sp.risk_level.value, "is_subagent": sp.is_subagent},
                ),
            )
            specs.append(sp)
        except AuthorizationError:
            continue
    return specs


TOOL_RETRY_NOTICE = "\n\n[运行时提示：上次工具参数因输出长度限制被截断，整批均未执行。请缩小查询范围，一次只生成一个完整的工具调用。]"


@dataclass(frozen=True)
class ModelStepOptions:
    tool_specs: Sequence[Any]
    notice: str
    tool_choice: Optional[str]

    def can_retry_truncation(self, *, step: int, max_steps: int, already_retried: bool) -> bool:
        # The next request must allow tools, leaving one final step to summarize their results.
        return bool(self.tool_specs) and not already_retried and step < max_steps - 1

    def wire_overhead(self) -> int:
        overhead = 0
        if self.tool_specs:
            schemas = [wire_spec(spec) for spec in self.tool_specs]
            overhead = estimate_tokens(json.dumps(schemas, ensure_ascii=False))
        return overhead + (estimate_tokens(self.notice) + 4 if self.notice else 0)

    def apply_notice(self, messages: Sequence[Message]) -> Sequence[Message]:
        return _append_step_notice(messages, self.notice) if self.notice else messages


def model_step_options(model, specs, *, final_notice="", retry=False) -> ModelStepOptions:
    if final_notice:
        if supports_tool_choice(model):
            return ModelStepOptions(specs, final_notice, "none")
        return ModelStepOptions([], final_notice, None)
    return ModelStepOptions(specs, TOOL_RETRY_NOTICE if retry else "", None)


async def invoke_model_step(*, model, messages, options: ModelStepOptions, ctx: ExecutionContext) -> Message:
    """Send exactly the prepared messages and tool selection."""
    kwargs = {"tool_choice": options.tool_choice} if options.tool_choice else {}
    msg = await model.generate(messages=messages, tool_specs=options.tool_specs, ctx=ctx, **kwargs)
    cleaned = strip_dsml_markup(msg.content or "")
    return replace(msg, content=cleaned) if cleaned != (msg.content or "") else msg
