"""Regression cases for model input preparation, cancellation, and tool-call streams."""

from __future__ import annotations

import asyncio
import json
import unittest

import httpx

from agent_runtime import AgentRuntimeApp, AgentMiddleware, AuthScope, ExecutionContext, Message, RiskLevel, ToolCall, tool
from agent_runtime.framework.context.session_request import prepare_session_request
from agent_runtime.framework.core.config import ModelSettings
from agent_runtime.framework.core.model_step import TOOL_RETRY_NOTICE, wire_message
from agent_runtime.infra.llm.provider import OpenAICompatibleProvider
from tests._pg_harness import reset_test_db


class ModelLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_review_applies_before_streaming_to_app_and_request(self):
        store = reset_test_db()
        models, app_events, request_events = [], [], []

        class Model:
            async def generate(self, *, messages, tool_specs, ctx):
                models.append(ctx.model_name)
                await ctx.emit("token", {"text": "draft"})
                return Message("assistant", "draft")

        class Review(AgentMiddleware):
            async def after_model(self, response, ctx):
                return Message("assistant", "reviewed")

        app = AgentRuntimeApp(model=Model(), store=store, middlewares=[Review()], on_event=app_events.append)
        ctx = ExecutionContext("trace", "review", AuthScope("reader"), "request",
                               model_name="chosen-model", on_event=request_events.append)
        result = await app.run_turn("check", ctx=ctx)
        await app.compactor.drain()
        self.assertEqual(models, ["chosen-model"])
        self.assertEqual(store.get_run(result["run_id"]).model_name, "chosen-model")
        self.assertEqual(result["final_answer"], "reviewed")
        self.assertEqual(store.list_messages("review")[-1].content, "reviewed")
        self.assertEqual(request_events, app_events)
        self.assertEqual([e.data for e in request_events if e.event == "token"], [{"text": "reviewed", "model_step": 1}])
        self.assertEqual(request_events[0].event, "message_saved")

    async def test_same_provider_id_yields_separate_writes_receipts_and_events(self):
        store = reset_test_db()
        writes, events, requests, steps = [], [], [], []
        plans = []

        @tool(risk_level=RiskLevel.WRITE)
        def record(value: str, ctx):
            writes.append((value, ctx.tool_call_id, ctx.op_key))
            return value

        class Model:
            async def generate(self, *, messages, ctx, **kwargs):
                await ctx.emit("token", {"text": "draft"})
                requests.append([wire_message(m) for m in messages])
                values = {1: ["A", "B"], 2: ["C"]}.get(len(requests), [])
                calls = [ToolCall("same", "record", {"value": v}) for v in values]
                return Message("assistant", "" if calls else "done", calls)

        async def on_event(event):
            if event.event == "step_saved":
                plans.append(event.data["tool_calls"])
            if event.event in ("step_saved", "token"):
                steps.append((event.event, event.data["model_step"]))
            if event.event == "tool_status":
                events.append((event.data["phase"], event.data["tool_call_id"]))

        app = AgentRuntimeApp(store=store, model=Model(), tools=[record], on_event=on_event)
        result = await app.run_turn("record A, B, C", thread_id="writes")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(steps, [("token", 1), ("step_saved", 1), ("token", 2), ("step_saved", 2), ("token", 3)])
        self.assertEqual([v for v, _, _ in writes], ["A", "B", "C"])
        ids = [cid for _, cid, _ in writes]
        self.assertEqual(plans, [[{"id": cid, "name": "record", "is_subagent": False} for cid in batch]
                                 for batch in (ids[:2], ids[2:])])
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(len({key for _, _, key in writes}), 3)
        for phase in ("started", "done"):
            self.assertEqual([cid for p, cid in events if p == phase], ids)
        messages = store.list_messages("writes")
        self.assertEqual([m.metadata["subagent_calls"] for m in messages if m.tool_calls], [[], []])
        stored = [wire_message(m) for m in messages]
        for history in (stored, requests[-1]):
            self.assertEqual([c["id"] for m in history for c in m.get("tool_calls", [])], ids)
            self.assertEqual([(m["tool_call_id"], m["content"]) for m in history if m["role"] == "tool"],
                             list(zip(ids, ["A", "B", "C"])))
        await app.compactor.drain()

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
                if event.data["tool"] == "read_fast":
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
        turn = store.list_messages("parallel")
        slow, fast = next(m.tool_calls for m in turn if m.tool_calls)
        self.assertEqual(statuses, [(fast.id, "ok"), (slow.id, "cancelled")])
        await app.run_turn("hi", thread_id="parallel", scope=scope)
        for history in (turn, requests[-1]):
            results = [m for m in history if m.role == "tool"]
            self.assertEqual([m.tool_call_id for m in results], [slow.id, fast.id])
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
        app.store.create_thread(ctx.auth_scope, ctx.thread_id, "preview")
        transformed = await app.middlewares.run_transform_user_input("secret", ctx)
        app.store.record_turn_start(ctx.thread_id, ctx.trace_id, "secret", model_text=transformed)
        messages, options, stats, fixed = await prepare_session_request(
            ctx, registry=app.registry, access_controller=app.access_controller,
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
        self.assertEqual(app.store.list_messages(ctx.thread_id)[0].content, "secret")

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
                orders = [call.args["order"] for m in history for call in m.tool_calls]
                self.assertEqual(orders, ["confirmed"] if name == "recovered" else [])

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

        store, events = reset_test_db(), []
        app = AgentRuntimeApp(
            store=store, model=Model(), tools=[lookup], on_event=events.append,
            subagents=[SubAgentProfile("analyst", "Verify a record", "Check it", ("lookup",), max_steps=3)],
        )
        result = await app.run_turn("lookup", thread_id="delegate")
        saved = next(m for m in store.list_messages("delegate") if m.tool_calls)
        call_id = saved.tool_calls[0].id
        self.assertEqual(saved.metadata["subagent_calls"], [call_id])
        plan = next(e.data["tool_calls"] for e in events if e.event == "step_saved")
        self.assertEqual(plan, [{"id": call_id, "name": "call_analyst", "is_subagent": True}])
        self.assertEqual(result["final_answer"], "checked")
        self.assertEqual(executions, ["read"])
        self.assertEqual([tools for _, tools in attempts], [["lookup"], ["lookup"], []])
        self.assertEqual(attempts[1][0][-1], TOOL_RETRY_NOTICE.strip())
