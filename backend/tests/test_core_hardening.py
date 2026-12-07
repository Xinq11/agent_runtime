"""Runtime lifecycle, scoped recovery, tool identity, and structured observability."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest

import httpx
from agent_runtime.infra.observability import ObservabilityHub

from agent_runtime import (
    AgentRuntimeApp,
    AuthScope,
    ExecutionContext,
    Message,
    RiskLevel,
    SubAgentProfile,
    ToolCall,
    tool,
)
from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget, resolve_model_window
from agent_runtime.framework.core.config import ModelSettings
from agent_runtime.framework.core.runs import RunConflictError
from agent_runtime.framework.tools.gateway import ToolGateway, compute_op_key
from agent_runtime.framework.tools.registry import ToolRegistry
from agent_runtime.framework.tools.subagent import run_readonly_subagent
from agent_runtime.infra.llm.provider import OpenAICompatibleProvider

try:
    from tests._pg_harness import get_test_store, reset_test_db
except ImportError:
    from _pg_harness import get_test_store, reset_test_db


class TestCoreHardening(unittest.TestCase):
    def setUp(self):
        reset_test_db()

    def test_01_zombie_running_run_auto_reaped_while_paused_run_preserved(self):
        store = get_test_store()
        obs = ObservabilityHub(get_test_store(), emit_stdout_logs=False)
        runtime = AgentRuntimeApp(store=store, obs=obs)
        scope = AuthScope("u_alice", ("employee",))

        store.create_thread(scope, "th_zombie", "Zombie Run Test")
        r1 = runtime.run_service.start_run(
            scope=scope, thread_id="th_zombie", trace_id="tr_1", request_id="req_1"
        )
        # Fresh active running run blocks a concurrent run
        with self.assertRaises(RunConflictError):
            runtime.run_service.start_run(
                scope=scope, thread_id="th_zombie", trace_id="tr_2", request_id="req_2"
            )

        # Heartbeat keeps active run fresh
        self.assertTrue(runtime.run_service.heartbeat_run(r1.run_id))

        # Simulate crashed worker by backdating `updated_at` past stale threshold
        with store.transaction() as cur:
            cur.execute(
                "UPDATE agent_runs SET updated_at = clock_timestamp() - interval '600 seconds' WHERE run_id=%s",
                (r1.run_id,),
            )

        # Next `start_run` automatically reaps the zombie run and succeeds without 409!
        r2 = runtime.run_service.start_run(
            scope=scope, thread_id="th_zombie", trace_id="tr_3", request_id="req_3"
        )
        self.assertEqual(r2.status, "running")
        old = store.get_run(r1.run_id)
        self.assertEqual(old.status, "failed")
        self.assertEqual(old.error_detail, "stale_run_recovered")
        self.assertTrue(any(e.get("reason") == "conflict_recovery" and e["count"] == 1 for e in obs.recent_events))

        # Now mark `r2` as `paused` (waiting for human approval) and backdate it far in the past
        runtime.run_service.mark_paused(r2.run_id)
        with store.transaction() as cur:
            cur.execute(
                "UPDATE agent_runs SET updated_at = clock_timestamp() - interval '600 seconds' WHERE run_id=%s",
                (r2.run_id,),
            )
        # Reaper MUST NEVER kill `paused` runs waiting for human approval
        self.assertEqual(runtime.run_service.reap_stale_runs(stale_after_sec=1.0), 0)
        self.assertEqual(store.get_run(r2.run_id).status, "paused")

    def test_02_run_query_checks_owner_after_live_stream_closes(self):
        from agent_runtime.api.chat_stream import get_run
        from fastapi import HTTPException

        async def check():
            store = get_test_store()
            class Model:
                async def generate(self, **kwargs):
                    return Message("assistant", "persisted")
            runtime = AgentRuntimeApp(store=store, model=Model())
            result = await runtime.run_turn("hi", scope=AuthScope("owner"))
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=runtime)),
                                      headers={"X-User-Id": "owner"})
            record = await get_run(result["run_id"], request)
            self.assertEqual(record["status"], "completed")
            self.assertEqual(store.list_messages(record["thread_id"])[-1].content, "persisted")
            request.headers["X-User-Id"] = "other"
            with self.assertRaises(HTTPException) as denied:
                await get_run(result["run_id"], request)
            self.assertEqual(denied.exception.status_code, 404)
        asyncio.run(check())

    def test_03_write_timeout_preserves_business_operation_key(self):
        keys = []
        @tool(risk_level=RiskLevel.WRITE, timeout_sec=0.02)
        async def submit(ctx: ExecutionContext):
            keys.append(ctx.op_key)
            await asyncio.Event().wait()

        async def check():
            app = AgentRuntimeApp(store=get_test_store(), tools=[submit])
            ctx = ExecutionContext("tr", "thread", AuthScope("owner"), "request")
            call = ToolCall("order", "submit", {})
            result = await app.gateway.execute_one(call, ctx)
            self.assertEqual(result.error_code, "write_outcome_unknown")
            self.assertEqual(keys, [compute_op_key(ctx, call)])
        asyncio.run(check())

    def test_poll_after_fast_restart_recovers_orphan(self):
        store = get_test_store()
        scope = AuthScope("owner")
        store.create_thread(scope, "orphan", "test")
        run = AgentRuntimeApp(store=store).run_service.start_run(
            scope=scope, thread_id="orphan", trace_id="tr", request_id="req"
        )
        restarted = AgentRuntimeApp(store=store).run_service
        self.assertEqual(restarted.reap_stale_runs(), 0)
        self.assertEqual(restarted.get_run(scope, run.run_id).status, "running")
        with store.transaction() as cur:
            cur.execute("UPDATE agent_runs SET updated_at=to_timestamp(0) WHERE run_id=%s", (run.run_id,))
        self.assertEqual(restarted.get_run(scope, run.run_id).status, "failed")

    def test_04_subagent_applies_context_budget_and_returns_answer(self):
        async def _run():
            store = get_test_store()
            @tool(risk_level=RiskLevel.READ)
            def big_lookup(q: str) -> str:
                """Return a sizable read-only snippet."""
                return "data " * 120

            reg = ToolRegistry()
            reg.register(big_lookup)
            reg.freeze()
            gw = ToolGateway(store=store, registry=reg)

            seen_msg_counts = []

            class SubModel:
                def __init__(self):
                    self.step = 0

                async def generate(self, *, messages, tool_specs, ctx, tool_choice=None):
                    self.step += 1
                    seen_msg_counts.append(len(messages))
                    if self.step == 1:
                        return Message("assistant", "", [ToolCall("sub_c1", "big_lookup", {"q": "a"})])
                    return Message("assistant", "华东区汇总完成。")

            profile = SubAgentProfile(
                subagent_name="analyst",
                description="Read-only analyst",
                system_prompt="你是只读分析师",
                allowed_tools=("big_lookup",),
                max_steps=3,
                budget=ContextBudget(max_window_tokens=1200, reserve_output_tokens=200),
            )
            parent_ctx = ExecutionContext(
                trace_id="tr_sub",
                thread_id="th_sub",
                request_id="req_sub",
                auth_scope=AuthScope("u_alice", ("employee",)),
            )

            # Use real ObservabilityHub for span context manager
            from agent_runtime.infra.observability import ObservabilityHub

            hub = ObservabilityHub(store)
            ans = await run_readonly_subagent(
                profile=profile,
                goal="查华东区数据",
                parent_ctx=parent_ctx,
                model_client=SubModel(),
                tool_gateway=gw,
                obs=hub,
            )
            self.assertEqual(ans, "华东区汇总完成。")
            self.assertEqual(len(seen_msg_counts), 2)
            self.assertTrue(any(e["event"] == "subagent_done" for e in hub.recent_events))

        asyncio.run(_run())

    def test_05_llm_transient_retry_pre_token_safety_cache_metrics_and_multi_provider(self):
        # 1. Model context window presets
        self.assertEqual(resolve_model_window("deepseek-chat"), 65536)
        self.assertEqual(resolve_model_window("gpt-4o"), 128000)
        self.assertEqual(resolve_model_window("claude-3-7-sonnet-20250219"), 200000)
        self.assertEqual(ContextBudget.for_model("qwen-plus").max_window_tokens, 128000)

        # 2. Retry on transient 429 & 503 BEFORE any token emitted, then succeed + record cache hit ratio
        attempts = {"n": 0}
        sse_body = (
            'data: {"choices":[{"delta":{"content":"你好"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":20,"prompt_cache_hit_tokens":800}}\n\n'
            "data: [DONE]\n\n"
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, request=request)
            if attempts["n"] == 2:
                return httpx.Response(503, request=request)
            return httpx.Response(200, text=sse_body, request=request)

        async def _run_retry():
            obs = ObservabilityHub(get_test_store(), emit_stdout_logs=False)
            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
                provider = OpenAICompatibleProvider(
                    client,
                    obs,
                    settings=ModelSettings(api_key="sk-test", model="deepseek-chat", mode="deepseek"),
                    max_retries=2,
                    retry_base_delay_sec=0.0,
                )
                ctx = ExecutionContext(trace_id="tr_llm", thread_id="th_llm", request_id="req_llm", auth_scope=AuthScope("u_alice"))
                msg = await provider.generate(
                    messages=[Message("user", "hi")],
                    tool_specs=[],
                    ctx=ctx,
                )
            self.assertEqual(msg.content, "你好")
            self.assertEqual(attempts["n"], 3)
            events = obs.recent_events
            self.assertEqual([e["reason"] for e in events if e["event"] == "llm_retry"], ["http_429", "http_503"])
            usage, = [e for e in events if e["event"] == "llm_usage"]
            self.assertEqual((usage["input_tokens"], usage["cache_tokens"]), (1000, 800))

        asyncio.run(_run_retry())

    def test_06_compaction_emits_duration_and_outcome_metrics(self):
        async def _run():
            obs = ObservabilityHub(get_test_store(), emit_stdout_logs=False)

            class MemHistory:
                def __init__(self):
                    self.messages = [
                        Message("user", "u" * 300, msg_id=1),
                        Message("assistant", "a" * 3000, msg_id=2),
                        Message("user", "latest question", msg_id=3),
                    ]
                    self.summary = ("", 0)

                def get_summary(self, thread):
                    return self.summary

                def list_messages(self, thread, after):
                    return [m for m in self.messages if m.msg_id > after]

                list_context_messages = list_messages

                def save_summary_if_current(self, thread, text, cursor, *, expected_cursor=None):
                    if expected_cursor is not None and self.summary[1] != expected_cursor:
                        return False
                    self.summary = (text, cursor)
                    return True

            store = MemHistory()
            budget = ContextBudget(
                max_window_tokens=1000, reserve_output_tokens=100, max_extra_context_tokens=50, max_summary_tokens=80
            )
            compactor = SessionCompactor(store, None, budget, obs=obs)
            ctx = ExecutionContext(trace_id="tr_cmp", thread_id="th_cmp", request_id="req_cmp", auth_scope=AuthScope("u_alice"))
            compactor.schedule(ctx, fixed_tokens=20)
            await compactor.drain()

            event, = [e for e in obs.recent_events if e["event"] == "context_compacted"]
            self.assertEqual((event["trigger"], event["outcome"]), ("soft", "fallback"))
            self.assertGreaterEqual(event["duration_ms"], 0)

        asyncio.run(_run())

    def test_07_async_identity_and_access_controller_work_on_all_routes(self):
        from agent_runtime.api.schemas import CreateThreadRequest
        from agent_runtime.api.state import read_output_artifact, runtime_state
        from agent_runtime.api.threads import create_thread, list_threads
        from agent_runtime.framework.core.security import AccessDecision

        class AsyncResolver:
            async def resolve(self, context):
                await asyncio.sleep(0)
                return AuthScope("u_async", ("employee",))

        class AsyncController:
            async def check(self, scope, action, resource):
                await asyncio.sleep(0)
                if action == "tool:list" and resource.id == "hidden_tool":
                    return AccessDecision(allowed=False, reason="hidden")
                return AccessDecision(allowed=True)

        async def _run():
            store = get_test_store()

            @tool(risk_level=RiskLevel.READ)
            def hidden_tool(x: str) -> str:
                """Should be hidden from /state budget by AccessController."""
                return x

            runtime = AgentRuntimeApp(
                store=store,
                tools=[hidden_tool],
                access_controller=AsyncController(),
            )
            fake_req = SimpleNamespace(
                app=SimpleNamespace(
                    state=SimpleNamespace(
                        runtime=runtime,
                        identity_resolver=AsyncResolver(),
                    )
                ),
                headers={},
            )

            created = await create_thread(fake_req, CreateThreadRequest(thread_id="th_async_1", title="Async Test"))
            self.assertEqual(created["thread_id"], "th_async_1")
            listed = await list_threads(fake_req)
            self.assertIsInstance(listed["threads"], list)

            ctx = ExecutionContext(
                trace_id="tr_async_1",
                thread_id="th_async_1",
                request_id="req_async_1",
                auth_scope=AuthScope("u_async", ("employee",)),
            )
            store.record_turn_start("th_async_1", "tr_async_1", "hi")
            blob = store.save_tool_output(ctx, "read", "abcdef", "abc")
            self.assertEqual(blob.oss_key, f"outputs/{blob.ref_id}.txt")

            page_resp = await read_output_artifact(blob.ref_id, fake_req, offset=0, limit=3)
            self.assertIn("abc", page_resp["content"])

            st = await runtime_state(fake_req, thread_id="th_async_1")
            self.assertIn("context_budget", st)

            store.bootstrap()
            self.assertEqual(store.list_messages(ctx.thread_id)[0].content, "hi")

            # `RunService.shutdown()` cancels in-flight tracked tasks cleanly
            async def _hang():
                await asyncio.sleep(10)

            t = asyncio.create_task(_hang())
            runtime.run_service.attach_task("run_shutdown_1", t)
            await runtime.run_service.shutdown(timeout_sec=1.0)
            self.assertTrue(t.done())

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
