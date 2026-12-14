"""Exercise fresh and resumed batches through the same gateway."""
import unittest
from unittest.mock import Mock

from agent_runtime import AuthScope, ExecutionContext, RiskLevel, ToolCall, ToolResult, tool
from agent_runtime.framework.core.model_step import tool_result_to_message
from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
from agent_runtime.framework.tools.gateway import ToolGateway, ToolRegistry


class BatchPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Mock()
        self.events = []
        self.effects = []

        async def emit(event):
            self.events.append(event.data)

        self.ctx = ExecutionContext("trace", "thread", AuthScope(), "request", on_event=emit)
        registry = ToolRegistry()
        register_immutable_builtin_tools(registry, self.store)
        self.gateway = ToolGateway(self.store, registry, emit_events=True)

        @tool(risk_level=RiskLevel.WRITE)
        def conflict():
            return ToolResult("", "conflict", "conflict", ok=False, error_code="conflict")

        @tool(risk_level=RiskLevel.WRITE)
        def publish():
            self.effects.append("published")
            return "ok"

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def pay():
            self.effects.append("paid")
            return "ok"

        @tool
        def inspect_status():
            return "checked"

        for spec in (conflict, publish, pay, inspect_status):
            registry.register(spec)

    async def test_failed_write_skips_writes_but_allows_reads_live_and_resumed(self):
        for completed in ({}, {"a": False}):
            self.events.clear()
            results = await self.gateway.execute_batch([
                ToolCall("a", "conflict"), ToolCall("b", "publish"),
                ToolCall("c", "inspect_status"), ToolCall("d", "pay"),
            ], self.ctx, completed=completed)
            skipped = [r for r in results if r.error_code == "previous_write_failed"]
            self.assertEqual([r.tool_call_id for r in skipped], ["b", "d"])
            self.assertTrue(all(tool_result_to_message(r).metadata["skipped"] for r in skipped))
            self.assertEqual([(e["tool_call_id"], e["phase"]) for e in self.events
                              if e["tool_call_id"] in ("b", "d")], [("b", "skipped"), ("d", "skipped")])
            self.assertTrue(any(r.tool_call_id == "c" and r.ok for r in results))
            self.assertEqual(self.effects, [])
            self.store.get_or_create_approval.assert_not_called()

    async def test_invalid_or_rejected_question_is_not_a_failed_write(self):
        for completed in ({}, {"q": False}):
            results = await self.gateway.execute_batch([
                ToolCall("q", "ask_user"), ToolCall("q2", "ask_user", {"question": "when?"}),
                ToolCall("p", "publish"),
            ], self.ctx, completed=completed)
            self.assertEqual([r.error_code for r in results[-2:]], ["deferred_until_clarification"] * 2)
            self.assertEqual(self.events[-1]["phase"], "skipped")
            self.assertEqual(self.effects, [])
            self.store.get_or_create_approval.assert_not_called()
