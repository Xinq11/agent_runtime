"""Tool execution gateway: validation -> approval -> write dispatch -> timeout -> file spill."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import logging
import math
from typing import Any, List, Optional

import httpx

from agent_runtime.framework.core.config import SyncToolCalls, log_event, open_span_async
from agent_runtime.framework.core.contracts import (
    ApprovalTicket,
    ExecutionContext,
    RiskLevel,
    ToolCall,
    ToolResult,
    WriteReceiptError,
    WriteReconciliationRequired,
    canonical_hash,
    estimate_tokens,
    truncate_to_tokens,
)
from agent_runtime.framework.core.security import (
    AccessControlError,
    AuthorizationError,
    ResourceRef,
    enforce_check,
)
from agent_runtime.framework.tools.registry import IMMUTABLE_BUILTIN_NAMES, ToolRegistry, ToolSpec


def _error(call: ToolCall, code: str, detail: str = "") -> ToolResult:
    return ToolResult(call.id, call.name, f"[{code}] {detail}".rstrip(), ok=False, error_code=code)


def _json_value(value: Any) -> bool:
    if type(value) is dict:
        return all(isinstance(k, str) and _json_value(v) for k, v in value.items())
    if type(value) is list:
        return all(_json_value(v) for v in value)
    if type(value) is float:
        return math.isfinite(value)
    return value is None or type(value) in (int, str, bool)


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return type(value) is int or (isinstance(value, float) and math.isfinite(value))
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _schema_error(value: Any, schema: dict, path: str) -> Optional[str]:
    alternatives = schema.get("anyOf")
    if alternatives and all(_schema_error(value, option, path) for option in alternatives):
        return f"arg '{path}' does not match any allowed type"
    expected = schema.get("type", "")
    types = expected if isinstance(expected, list) else [expected]
    if expected and not any(_matches_json_type(value, typ) for typ in types):
        return f"arg '{path}' expected {expected}, got {type(value).__name__}"
    allowed_enum = schema.get("enum")
    if allowed_enum is not None:
        if not any(
            value == candidate and (type(value) is bool) == (type(candidate) is bool)
            for candidate in allowed_enum
        ):
            return f"arg '{path}' must be one of {allowed_enum!r}"
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", math.inf):
            return f"invalid array length for '{path}'"
        prefix = schema.get("prefixItems", ())
        for index, item in enumerate(value):
            field = prefix[index] if index < len(prefix) else schema.get("items")
            if isinstance(field, dict):
                error = _schema_error(item, field, f"{path}[{index}]")
                if error:
                    return error
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                return f"missing argument '{path}.{key}'"
        for key, item in value.items():
            field = properties.get(key, schema.get("additionalProperties"))
            child_path = f"{path}.{key}" if path else key
            if field is False:
                return f"unexpected argument '{child_path}'"
            if isinstance(field, dict):
                error = _schema_error(item, field, child_path)
                if error:
                    return error
    return None


def compute_op_key(ctx: ExecutionContext, call: ToolCall) -> str:
    """Per-action idempotency key bound to persisted tool_call.id so multi-write turns never collide."""
    parts = [ctx.thread_id, ctx.auth_scope.user_id, ctx.request_id, call.name]
    if call.id:
        parts.append(call.id)
    return canonical_hash(parts)


class ApprovalRequired(Exception):
    def __init__(self, ticket: ApprovalTicket):
        self.ticket = ticket
        super().__init__(ticket.review_id)


class ToolGateway:
    def __init__(
        self,
        store,
        registry,
        tracer=None,
        max_result_tokens=450,
        loop_limit=3,
        middlewares=None,
        access_controller=None,
        emit_events: bool = False,
    ):
        if max_result_tokens < 1 or loop_limit < 1:
            raise ValueError("tool budgets must be positive")
        self.sync_calls = SyncToolCalls()
        self.store = store
        self.registry = registry
        self.tracer = tracer
        self.max_result_tokens = max_result_tokens
        self.loop_limit = loop_limit
        self.middlewares = middlewares
        self.access_controller = access_controller
        self.emit_events = emit_events

    async def execute_one(
        self, call: ToolCall, ctx: ExecutionContext, loop_counts=None
    ) -> ToolResult:
        if not self.emit_events:
            return await self._run_one(call, ctx, loop_counts)

        await self._tool_status(call, ctx, "started", "running")
        fields: dict[str, Any] = {}
        status = "error"
        try:
            result = await self._run_one(call, ctx, loop_counts)
            status = "ok" if result.ok else result.error_code or "error"
            fields.update(
                ok=result.ok,
                truncated=result.truncated,
                ref_id=result.ref_id,
                oss_key=result.metadata.get("oss_key"),
                preview=result.content[:240],
            )
            if result.ok and "written_file" in result.metadata:
                fields["written_file"] = result.metadata["written_file"]
            return result
        except ApprovalRequired:
            status = "approval_required"
            raise
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            phase = "paused" if status == "approval_required" else "done"
            await self._tool_status(call, ctx, phase, status, **fields)

    async def _tool_status(self, call, ctx, phase, status, **fields):
        spec = self.registry.get(call.name)
        if phase != "started":
            log_event(self.tracer, "tool_status", ctx.trace_id, ctx.thread_id,
                      tool=call.name, known_tool=spec is not None, status=status)
        await ctx.emit("tool_status", {
            "tool": call.name, "tool_call_id": call.id, "args": call.args,
            "agent": ctx.agent_name, "is_subagent": bool(spec and spec.is_subagent),
            "phase": phase, "status": status, **fields,
        })

    async def _run_one(
        self, call: ToolCall, ctx: ExecutionContext, loop_counts=None
    ) -> ToolResult:
        if ctx.check_cancelled():
            raise asyncio.CancelledError("Run cancelled before tool execution")
        if self.middlewares is not None:
            result = await self.middlewares.run_wrap_tool(
                call, ctx, lambda c, x: self._execute_core(c, x, loop_counts)
            )
        else:
            result = await self._execute_core(call, ctx, loop_counts)
        if ctx.check_cancelled():
            spec = self.registry.get(call.name)
            if spec and spec.risk_level == RiskLevel.READ:
                raise asyncio.CancelledError("Read completed after run cancellation")
        return result

    async def _check_permission(self, call, spec, ctx):
        if not spec.permitted(ctx.auth_scope) or (ctx.depth and ctx.auth_scope.allowed_tools is None):
            return _error(call, "permission_denied")
        if self.access_controller is not None:
            try:
                await enforce_check(
                    self.access_controller,
                    ctx.auth_scope,
                    "tool:invoke",
                    ResourceRef(
                        kind="tool",
                        id=call.name,
                        attrs={"risk_level": spec.risk_level.value, "is_subagent": spec.is_subagent},
                    ),
                )
            except AuthorizationError as exc:
                return _error(call, "permission_denied", exc.reason)
            except AccessControlError as exc:
                return _error(call, "acl_error", str(exc))
        return None

    async def _execute_core(
        self, call: ToolCall, ctx: ExecutionContext, loop_counts=None
    ) -> ToolResult:
        spec = self.registry.get(call.name)
        if spec is None:
            return _error(call, "unknown_tool")
        denied = await self._check_permission(call, spec, ctx)
        if denied:
            return denied
        if spec.is_subagent and ctx.depth >= ctx.max_depth:
            return _error(call, "max_depth")
        if type(call.args) is not dict:
            return _error(call, "invalid_args", "expected an object")
        if "__invalid_json__" in call.args:
            return _error(
                call,
                "invalid_args",
                f"malformed JSON tool arguments: {call.args.get('__json_error__', 'invalid JSON')}",
            )
        try:
            if not _json_value(call.args):
                return _error(call, "invalid_args", "expected JSON values")
            type_err = _schema_error(call.args, spec.parameters_schema or {}, "")
            if type_err:
                return _error(call, "invalid_args", type_err)
            args = deepcopy(call.args)
            digest = canonical_hash(args)
        except (ValueError, RecursionError, UnicodeError):
            return _error(call, "invalid_args")

        if loop_counts is not None:
            signature = canonical_hash([call.name, digest])
            loop_counts[signature] = loop_counts.get(signature, 0) + 1
            if loop_counts[signature] > self.loop_limit:
                return _error(call, "loop_broken", "连续调用相同工具和参数，已停止。")

        op_key: Optional[str] = None
        approval_reason = ""
        if spec.risk_level != RiskLevel.READ:
            op_key = compute_op_key(ctx, call)
            if spec.risk_level == RiskLevel.HIGH_RISK:
                summary: dict[str, Any] = {
                    "kind": "clarification" if call.name == "ask_user" else "approval",
                    "tool_name": call.name,
                    "args": args,
                    "tool_call_id": call.id,
                }
                if call.name == "ask_user":
                    summary.update(
                        question=args.get("question", ""),
                        options=args.get("options") or [],
                    )
                ticket = await asyncio.to_thread(
                    self.store.get_or_create_approval, ctx, op_key, call.name, digest, summary,
                )
                if ticket.decision == "pending":
                    raise ApprovalRequired(ticket)
                error = await asyncio.to_thread(self.store.consume_approval, ticket, ctx)
                if error:
                    return _error(call, error, ticket.reason or "")
                approval_reason = ticket.reason or ""

        async with open_span_async(
            self.tracer,
            trace_id=ctx.trace_id,
            operation_name=f"tool:{call.name}",
            parent_span_id=ctx.parent_span_id,
        ) as span:
            child = replace(
                ctx,
                parent_span_id=span.span_id if span else ctx.parent_span_id,
                op_key=op_key,
                tool_call_id=call.id,
                approval_reason=approval_reason,
            )
            if op_key and ctx.run_id:
                try:
                    recorded = await asyncio.to_thread(self.store.record_write_dispatch, ctx, call.id, op_key)
                except LookupError as exc:
                    return _error(call, "write_dispatch_unrecorded", str(exc))
                if not recorded:
                    raise asyncio.CancelledError("Run ended before write dispatch")
            receipt_key = op_key
            try:
                value = await asyncio.wait_for(self.sync_calls.invoke(spec.handler, args, child), spec.timeout_sec)
            except asyncio.CancelledError:
                raise
            except WriteReconciliationRequired as exc:
                if not op_key:
                    raise
                receipt_key = exc.op_key or op_key
                code = "write_receipt_error" if isinstance(exc, WriteReceiptError) else "write_outcome_unknown"
                result = _error(call, code, f"{exc}（操作 ID {receipt_key}）")
            except Exception as exc:
                # Inside a write handler an exception cannot prove the downstream did not commit.
                if op_key:
                    result = _error(call, "write_outcome_unknown",
                                    f"写入结果待核对（{type(exc).__name__}）。请使用操作 ID {op_key} 查询业务系统后再决定是否重试。")
                elif isinstance(exc, AuthorizationError):
                    result = _error(call, "permission_denied", exc.reason)
                elif isinstance(exc, AccessControlError):
                    result = _error(call, "acl_error", str(exc))
                elif isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)):
                    if self.sync_calls.pending:
                        logging.getLogger(__name__).warning(
                            "Tool '%s' timed out after %.1fs with %d sync worker thread(s) still running",
                            call.name,
                            spec.timeout_sec,
                            len(self.sync_calls.pending),
                        )
                    result = _error(call, "timeout", "工具执行超时。")
                else:
                    result = _error(call, "tool_error", type(exc).__name__)
            else:
                try:
                    if op_key and isinstance(value, ToolResult):
                        business_key = value.metadata.get("op_key")
                        if isinstance(business_key, str) and business_key.strip():
                            receipt_key = business_key
                    result = await asyncio.to_thread(self._format_result, call, spec, ctx, value)
                    if op_key and result.error_code in ("write_outcome_unknown", "write_receipt_error"):
                        result.ok = False
                        prefix = f"[{result.error_code}]"
                        if not result.content.startswith(prefix):
                            result.content = f"{prefix} {result.content}"
                        result.content += f"（操作 ID {receipt_key}）"
                except Exception as exc:
                    if op_key:
                        result = _error(call, "write_receipt_error",
                                        f"写入调用已返回，但回执处理失败（{type(exc).__name__}）。"
                                        f"请用操作 ID {receipt_key} 核对，勿自动重试。")
                    else:
                        result = _error(call, "tool_error", type(exc).__name__)
            if span is not None:
                span.status = "ok" if result.ok else "error"
                span.attributes.update({"truncated": result.truncated, "error_code": result.error_code})
            if op_key:
                result.metadata["op_key"] = receipt_key
                if op_key != receipt_key:
                    result.metadata["idempotency_key"] = op_key
            return result

    def _format_result(self, call, spec, ctx, value) -> ToolResult:
        if isinstance(value, ToolResult):
            result = replace(value, tool_call_id=call.id, tool_name=call.name, metadata=dict(value.metadata))
        else:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            result = ToolResult(call.id, call.name, text)
        if spec.bypass_truncation or estimate_tokens(result.content) <= self.max_result_tokens:
            return result
        placeholder = (
            "\n[truncated ref_id="
            + "0" * 36
            + ' chars=0..9999/999999 — 剩余 999999 字符，可调用 read_tool_output(ref_id="'
            + "0" * 36
            + '", offset=9999, limit=4000) 继续读取]'
        )
        preview = truncate_to_tokens(
            result.content, max(0, self.max_result_tokens - estimate_tokens(placeholder) - 1)
        )
        blob = self.store.save_tool_output(ctx, call.name, result.content, preview)
        remaining = max(0, blob.total_chars - len(preview))
        hint = (
            f"\n[truncated ref_id={blob.ref_id} chars=0..{len(preview)}/{blob.total_chars}"
            f' — 剩余 {remaining} 字符，可调用 read_tool_output(ref_id="{blob.ref_id}", offset={len(preview)}, limit=4000) 继续读取]'
        )
        if estimate_tokens(preview + hint) <= self.max_result_tokens:
            preview += hint
        else:
            short_hint = f"\n[truncated ref_id={blob.ref_id} chars=0..{len(preview)}/{blob.total_chars}]"
            if estimate_tokens(preview + short_hint) <= self.max_result_tokens:
                preview += short_hint
        meta = dict(result.metadata)
        if blob.oss_key:
            meta["oss_key"] = blob.oss_key
        return replace(result, content=preview, truncated=True, ref_id=blob.ref_id, metadata=meta)

    async def execute_batch(
        self,
        calls,
        ctx,
        loop_counts=None,
        max_parallel=4,
        *,
        completed: Optional[dict[str, bool]] = None,
        on_result=None,
    ) -> List[ToolResult]:
        if max_parallel < 1:
            raise ValueError("max_parallel must be positive")
        counts = loop_counts if loop_counts is not None else {}
        results: List[ToolResult] = []
        completed = completed or {}
        pending: list[ToolCall] = []

        async def record(result):
            results.append(result)
            if on_result is not None:
                await on_result(result)

        async def skip(call, reason, detail):
            result = _error(call, reason, detail)
            result.metadata["skipped"] = True
            await record(result)
            if self.emit_events:
                await self._tool_status(call, ctx, "skipped", reason, ok=False, preview=result.content)

        async def drain_reads():
            if not pending:
                return
            tasks = [asyncio.create_task(self.execute_one(c, ctx, counts)) for c in pending]
            pending.clear()
            try:
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                # A cancelled gather has no return value, but finished siblings still do.
                for task in tasks:
                    if task.done() and not task.cancelled() and task.exception() is None:
                        await record(task.result())
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

        # Only clarification can move ahead of a write. All other calls retain model order.
        calls = list(calls)
        # Only the first question is valid before the model has seen its answer.
        question = next((c for c in calls if c.name == "ask_user"), None)
        defer_remaining = False
        blocked = False
        deferred: list[ToolCall] = []
        for call in calls:
            spec = self.registry.get(call.name)
            risk = spec.risk_level if spec else RiskLevel.READ
            is_write = risk != RiskLevel.READ and call.name != "ask_user"
            if question is not None and risk != RiskLevel.READ:
                defer_remaining = True
            if call.id in completed:
                if is_write and not completed[call.id]:
                    blocked = True
                continue
            if defer_remaining and call is not question:
                deferred.append(call)
                continue
            if risk != RiskLevel.READ:
                await drain_reads()
                if blocked and is_write:
                    await skip(call, "previous_write_failed", "前序写入未成功，请重新判断后续操作。")
                    continue
                result = await self.execute_one(call, ctx, counts)
                await record(result)
                result.raise_for_write_failure()
                if is_write and not result.ok:
                    blocked = True
            else:
                pending.append(call)
                if len(pending) == max_parallel:
                    await drain_reads()
        await drain_reads()
        for call in deferred:
            await skip(call, "deferred_until_clarification", "请先确认澄清结果，再重新判断后续操作。")
        return results


__all__ = [
    "IMMUTABLE_BUILTIN_NAMES",
    "ToolGateway",
    "ToolRegistry",
    "ToolSpec",
    "compute_op_key",
]
