"""Shared native model/tool loop and OpenAI-compatible message preparation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import inspect
import json
from typing import Any, List, Optional, Sequence, Union

from agent_runtime.framework.core.config import uid
from agent_runtime.framework.core.contracts import (
    AuthScope,
    ExecutionContext,
    Message,
    ToolResult,
    TruncatedToolRequest,
    estimate_tokens,
)
from agent_runtime.framework.core.security import AuthorizationError, ResourceRef, enforce_check

def wire_message(m: Message) -> dict:
    """Serialize internal `Message` into OpenAI-compatible wire dictionary."""
    value: dict = {"role": m.role, "content": m.content}
    if m.tool_calls:
        value["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {
                    "name": c.name,
                    "arguments": json.dumps(
                        {"_invalid_json": c.args["__invalid_json__"]}
                        if isinstance(c.args, dict) and "__invalid_json__" in c.args
                        else c.args,
                        ensure_ascii=False,
                    ),
                },
            }
            for c in m.tool_calls
        ]
        if m.metadata.get("reasoning_content"):
            value["reasoning_content"] = m.metadata["reasoning_content"]
    if m.role == "tool":
        value["tool_call_id"] = m.tool_call_id
    return value


def wire_spec(spec: Any) -> dict:
    """Serialize `ToolSpec` using its canonical JSON Schema."""
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters_schema,
        },
    }


def tool_result_to_message(result: ToolResult) -> Message:
    """Convert a `ToolResult` into a structured `Message(role='tool')`."""
    return Message(
        role="tool",
        content=result.content,
        tool_call_id=result.tool_call_id,
        name=result.tool_name,
        metadata={
            **({"visuals": result.metadata["visuals"]} if result.tool_name == "read" and result.ok and "visuals" in result.metadata else {}),
            "ok": result.ok,
            **{key: result.metadata[key] for key in ("op_key", "idempotency_key", "written_file", "read_file", "skipped") if key in result.metadata},
            "ref_id": result.ref_id,
            "truncated": result.truncated,
        },
    )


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


async def can_list_tool(
    access_controller: Optional[Any],
    scope: Any,
    tool_name: str,
    *,
    risk_level: str = "read",
    is_subagent: bool = False,
) -> bool:
    """Return True if `access_controller` permits `tool:list` for `tool_name`."""
    if access_controller is None:
        return True
    try:
        await enforce_check(
            access_controller,
            scope,
            "tool:list",
            ResourceRef(
                kind="tool",
                id=tool_name,
                attrs={"risk_level": risk_level, "is_subagent": is_subagent},
            ),
        )
        return True
    except AuthorizationError:
        return False


async def filter_visible_tools(
    registry: Any,
    scope_or_ctx: Union[AuthScope, ExecutionContext],
    *,
    access_controller: Optional[Any] = None,
    include_subagents: bool = True,
) -> List[Any]:
    """Return tools permitted by scope + AccessController `tool:list` checks."""
    scope = scope_or_ctx.auth_scope if isinstance(scope_or_ctx, ExecutionContext) else scope_or_ctx
    raw_specs = registry.visible_specs(scope, include_subagents=include_subagents)
    if access_controller is None or not raw_specs:
        return list(raw_specs)
    specs = []
    for sp in raw_specs:
        if await can_list_tool(
            access_controller,
            scope,
            sp.name,
            risk_level=sp.risk_level.value,
            is_subagent=sp.is_subagent,
        ):
            specs.append(sp)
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

    async def prepare_messages(self, messages: Sequence[Message], ctx: ExecutionContext, mw) -> Sequence[Message]:
        """Observe the complete request before opening the model span."""
        if ctx.check_cancelled():
            raise asyncio.CancelledError("Run cancelled before model preparation")
        ctx.prompt_tokens = None
        if self.notice:
            messages = _append_step_notice(messages, self.notice)
        if mw is not None:
            await mw.run_on_before_model(messages, ctx)
        return messages


def model_step_options(model, specs, *, final_notice="", retry=False) -> ModelStepOptions:
    if final_notice:
        if supports_tool_choice(model):
            return ModelStepOptions(specs, final_notice, "none")
        return ModelStepOptions([], final_notice, None)
    return ModelStepOptions(specs, TOOL_RETRY_NOTICE if retry else "", None)


async def run_bounded_model_step(
    *,
    model: Any,
    messages: Sequence[Message],
    options: ModelStepOptions,
    ctx: ExecutionContext,
    step: int,
    max_steps: int,
    already_retried: bool,
    mw: Optional[Any] = None,
    final_fallback: str = "",
) -> Optional[Message]:
    """Run one model step with cancellation, bounded truncation retry, `after_model`, and final-step guard.

    Returns `None` when a `TruncatedToolRequest` qualifies for one regeneration retry.
    """
    if ctx.check_cancelled():
        raise asyncio.CancelledError("Run cancelled by user")
    listener = ctx.on_event
    review_output = mw is not None and mw.reviews_model_output
    if listener is not None:
        async def model_event(event):
            if event.event == "token":
                if review_output or ctx.depth:
                    return
                event.data = {**event.data, "model_step": step}
            await listener(event)
        ctx.on_event = model_event
    try:
        kwargs = {"tool_choice": options.tool_choice} if options.tool_choice else {}
        msg = await model.generate(messages=messages, tool_specs=options.tool_specs, ctx=ctx, **kwargs)
    except TruncatedToolRequest:
        if ctx.check_cancelled():
            raise asyncio.CancelledError("Run cancelled by user")
        if not options.can_retry_truncation(step=step, max_steps=max_steps, already_retried=already_retried):
            raise
        return None
    finally:
        ctx.on_event = listener
    if ctx.check_cancelled():
        raise asyncio.CancelledError("Run cancelled by user")
    if mw is not None:
        msg = await mw.run_after_model(msg, ctx)
    if step >= max_steps and (msg.tool_calls or not (msg.content or "").strip()):
        text = (msg.content or "").strip() or final_fallback
        msg = Message("assistant", text)
    elif msg.tool_calls:
        # Assign once to the accepted response. Approval resumes reuse the persisted calls.
        batch_id = uid("call")
        msg = replace(msg, tool_calls=[
            replace(call, id=f"{batch_id}_{index}") for index, call in enumerate(msg.tool_calls)
        ])
    if review_output and ctx.depth == 0 and msg.content:
        await ctx.emit("token", {"text": msg.content, "model_step": step})
    return msg

async def run_model_tool_loop(ctx, generate, dispatch, *, step=0, pending=None):
    """Generate a response, dispatch its tools, and repeat until completion or approval.

    A resumed turn begins with the persisted assistant response at its original step.
    Both callers use run_bounded_model_step to converge on a final answer at their limit.
    """
    retry_step = None
    message = pending
    while True:
        if ctx.check_cancelled():
            raise asyncio.CancelledError("Run cancelled by user")
        if message is None:
            step += 1
            message = await generate(step, retry_step == step, retry_step is not None)
            if message is None:
                retry_step = step + 1
                continue
        if not message.tool_calls:
            return message, [], step
        tickets = await dispatch(message, step)
        if tickets:
            return message, tickets, step
        message = None
