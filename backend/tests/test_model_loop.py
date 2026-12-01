"""Regression cases for model input preparation, cancellation, and tool-call streams."""

from __future__ import annotations

import asyncio
import json
import unittest

import httpx

from agent_runtime import AgentRuntimeApp, AgentMiddleware, AuthScope, ExecutionContext, Message, RiskLevel, ToolCall, tool
from agent_runtime.framework.context.session_request import prepare_session_request
from agent_runtime.framework.core.config import ModelSettings
from agent_runtime.framework.core.model_step import TOOL_RETRY_NOTICE
from agent_runtime.infra.llm.provider import OpenAICompatibleProvider
from tests._pg_harness import reset_test_db


class ModelLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_abort_keeps_finished_parallel_read_in_transcript_order(self):
        store = reset_test_db()
        fast_done = asyncio.Event()
        slow_started = asyncio.Event()
        statuses = []
        requests = []

        @tool()
        async def read_fast() -> str:
            """Finish before the sibling read."""
            return "verified"

        @tool()
        async def read_slow() -> str:
            """Wait for cancellation."""
            slow_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "late"  # Simulate a client completing while cancellation is propagating.

        async def on_event(event):
            if event.event == "tool_status" and event.data["phase"] == "done":
                statuses.append((event.data["tool_call_id"], event.data["status"]))
                if event.data["tool_call_id"] == "fast":
                    fast_done.set()

        class Model:
            async def generate(self, *, messages, tool_specs, ctx):
                requests.append(list(messages))
                if len(requests) == 1:
                    return Message("assistant", "", [
                        ToolCall("slow", "read_slow", {}), ToolCall("fast", "read_fast", {}),
                    ])
                return Message("assistant", "hello")

        app = AgentRuntimeApp(store=store, model=Model(), tools=[read_slow, read_fast], on_event=on_event)
        scope = AuthScope("reader")
        task = asyncio.create_task(app.run_turn("lookup", thread_id="parallel", scope=scope))
        await asyncio.wait_for(asyncio.gather(fast_done.wait(), slow_started.wait()), 5)
        await app.abort_run(scope=scope, thread_id="parallel")
        self.assertEqual((await asyncio.wait_for(task, 5))["status"], "cancelled")
        self.assertEqual(statuses, [("fast", "ok"), ("slow", "cancelled")])
        await app.run_turn("hi", thread_id="parallel", scope=scope)
        for history in (store.list_messages("parallel"), requests[-1]):
            results = [m for m in history if m.role == "tool"]
            self.assertEqual([m.tool_call_id for m in results], ["slow", "fast"])
            self.assertTrue(results[0].metadata["cancelled"])
            self.assertEqual(results[1].content, "verified")
        self.assertEqual(len(requests), 2)

    async def test_preview_assembles_scoped_request_without_invoking_model(self):
        class CustomerContext(AgentMiddleware):
            async def transform_user_input(self, text, ctx):
                return text.replace("secret", "redacted")

            async def extra_context(self, latest_user_text, ctx):
                return "policy for " + latest_user_text

        app = AgentRuntimeApp(store=reset_test_db(), middlewares=[CustomerContext()])
        ctx = ExecutionContext("trace", "preview", AuthScope("owner", allowed_tools=("read",)), "req")
        user = Message("user", "secret")
        messages, options, stats, fixed = await prepare_session_request(
            ctx, [user], registry=app.registry, access_controller=app.access_controller,
            model=app.model, compactor=app.compactor, mw=app.middlewares, system_prompt="instructions",
            final_notice="final step",
        )
        self.assertEqual([s.name for s in options.tool_specs], ["read"])
        self.assertEqual(options.tool_choice, "none")
        self.assertEqual(messages[-1].content, "final step")
        self.assertEqual(messages[-2].content, "redacted")
        self.assertIn("policy for redacted", messages[1].content)
        self.assertFalse(stats["emergency"])
        self.assertGreater(fixed, options.wire_overhead())
        self.assertEqual(user.content, "secret")

    async def test_truncated_batch_never_executes_and_regeneration_is_bounded(self):
        store = reset_test_db()
        writes = []

        @tool(risk_level=RiskLevel.WRITE)
        async def submit_order(order: str) -> str:
            """Submit the given order."""
            writes.append(order)
            return "submitted"

        def fragment(index, order, arguments):
            return {"index": index, "id": order, "function": {"name": "submit_order", "arguments": arguments}}

        clipped = {"tool_calls": [fragment(0, "partial1", '{"order":"old"}'), fragment(1, "partial2", '{')]}
        complete = {"tool_calls": [fragment(0, "new", '{"order":"confirmed"}')]}
        truncated = (clipped, "length")
        cases = [
            ("recovered", 3, [truncated, (complete, "tool_calls"), ({"content": "ok"}, "stop")]),
            ("again", 6, [truncated, truncated]),
            ("no_budget", 2, [truncated]),
            ("text_visible", 5, [({**clipped, "content": "already visible"}, "length")]),
            ("text_only", 5, [({"content": "partial"}, "length")]),
            ("no_finish", 5, [(clipped, None)]),
        ]
        for name, budget, frames in cases:
            with self.subTest(name=name):
                payloads = []
                writes.clear()

                def respond(request):
                    delta, reason = frames[len(payloads)]
                    payloads.append(json.loads(request.content))
                    packet = {"choices": [{"delta": delta, "finish_reason": reason}]}
                    stream = "data: " + json.dumps(packet) + "\n\n"
                    if name == "recovered":
                        usage = [{"prompt_tokens": 57}, {"completion_tokens": 8}, {"prompt_tokens": 0}]
                        trailer = {"choices": [], "usage": usage[len(payloads) - 1]}
                        stream += "data: " + json.dumps(trailer) + "\n\n"
                    return httpx.Response(200, text=stream + "data: [DONE]\n\n")

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    model = OpenAICompatibleProvider(client, None, settings=ModelSettings("test"), max_retries=0)
                    app = AgentRuntimeApp(store=store, model=model, tools=[submit_order], max_steps=budget)
                    ctx = ExecutionContext(name, name, AuthScope("owner"), name)
                    run = app.run_turn("submit", ctx=ctx)
                    if name == "recovered":
                        self.assertEqual((await run)["final_answer"], "ok")
                        self.assertEqual(writes, ["confirmed"])
                        self.assertEqual(payloads[-1]["tool_choice"], "none")
                    else:
                        with self.assertRaisesRegex(ValueError, "incomplete model response"):
                            await run
                        self.assertEqual(writes, [])
                self.assertEqual(len(payloads), len(frames))
                spans = {s.operation_name: s.attributes for s in store.list_spans(name)}
                for step in range(1, len(frames) + 1):
                    attrs = spans[f"model#{step}"]
                    self.assertGreater(attrs["input_tokens_est"], 0)
                    actual = {1: 57, 3: 0}.get(step) if name == "recovered" else None
                    if actual is None:
                        self.assertNotIn("input_tokens_actual", attrs)
                        self.assertNotIn("input_tokens_delta", attrs)
                    else:
                        self.assertEqual(attrs["input_tokens_actual"], actual)
                        self.assertEqual(attrs["input_tokens_delta"], actual - attrs["input_tokens_est"])
                if len(frames) >= 2:
                    self.assertIn(TOOL_RETRY_NOTICE.strip(), payloads[1]["messages"][-1]["content"])
                    self.assertFalse(any(m.get("tool_calls") for m in payloads[1]["messages"]))
                history = store.list_messages(name)
                self.assertFalse(any(TOOL_RETRY_NOTICE.strip() in m.content for m in history))
                calls = [call.id for m in history for call in m.tool_calls]
                self.assertEqual(calls, ["new"] if name == "recovered" else [])

    async def test_subagent_regenerates_with_its_private_scope_and_budget(self):
        from agent_runtime.framework.tools.subagent import SubAgentProfile
        from agent_runtime.infra.llm.provider import TruncatedToolRequest

        attempts = []
        executions = []

        @tool()
        async def lookup() -> str:
            """Read an example record."""
            executions.append("read")
            return "record"

        class Model:
            async def generate(self, *, messages, tool_specs, ctx):
                if not ctx.depth:
                    if messages[-1].role == "tool":
                        return Message("assistant", messages[-1].content)
                    return Message("assistant", "", [ToolCall("delegate", "call_analyst", {"goal": "verify"})])
                attempts.append(([m.content for m in messages], [s.name for s in tool_specs]))
                if len(attempts) == 1:
                    raise TruncatedToolRequest()
                if len(attempts) == 2:
                    return Message("assistant", "", [ToolCall("read", "lookup", {})])
                return Message("assistant", "checked")

        app = AgentRuntimeApp(
            store=reset_test_db(), model=Model(), tools=[lookup],
            subagents=[SubAgentProfile("analyst", "Verify a record", "Check it", ("lookup",), max_steps=3)],
        )
        result = await app.run_turn("lookup")
        self.assertEqual(result["final_answer"], "checked")
        self.assertEqual(executions, ["read"])
        self.assertEqual([tools for _, tools in attempts], [["lookup"], ["lookup"], []])
        self.assertEqual(attempts[1][0][-1], TOOL_RETRY_NOTICE.strip())
