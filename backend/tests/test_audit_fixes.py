"""Regression tests for second-round SDK audit fixes."""

from __future__ import annotations

import asyncio
import builtins
import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

if "httpx" not in sys.modules and importlib.util.find_spec("httpx") is None:
    _fake_httpx = types.ModuleType("httpx")
    _fake_httpx.TimeoutException = TimeoutError
    sys.modules["httpx"] = _fake_httpx

from agent_runtime.framework.context.memory import ContextBudget, resolve_model_window
from agent_runtime.framework.core.contracts import (
    ApprovalTicket,
    AuthScope,
    ExecutionContext,
    Message,
    RiskLevel,
    RunRecord,
    SSEEvent,
    ToolCall,
)
from agent_runtime.framework.core.sse import RunEventBroker
from agent_runtime.infra.documents import DocumentValidationError, parse_uploaded_document


class AuditFixUnitTests(unittest.TestCase):
    def test_qwen3_7_plus_context_window_and_longest_prefix_match(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_MAX_WINDOW_TOKENS", None)
            self.assertEqual(resolve_model_window("qwen3.7-plus"), 128000)
            self.assertEqual(resolve_model_window("qwen3-max"), 128000)
            self.assertEqual(resolve_model_window("qwen3-vl-plus"), 256000)

    def test_sse_broker_open_closes_previous_and_close_checks_stream_identity(self):
        broker = RunEventBroker()
        s1 = broker.open("run-1")
        s2 = broker.open("run-1")

        # Overwriting an existing run_id closes the previous stream.
        self.assertTrue(s1.closed)
        self.assertFalse(s2.closed)

        # Closing stale stream s1 must NOT detach or close active stream s2.
        broker.close("run-1", s1)
        self.assertFalse(s2.closed)
        broker.publish(SSEEvent("token", {"text": "ok"}, run_id="run-1"))
        self.assertFalse(s2.queue.empty())

        # Closing active stream s2 detaches and closes it.
        broker.close("run-1", s2)
        self.assertTrue(s2.closed)

    def test_image_upload_without_pillow_returns_501_validation_error(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "PIL" or name.startswith("PIL."):
                raise ImportError("No module named 'PIL'")
            return real_import(name, *args, **kwargs)

        with patch.dict(sys.modules, {"PIL": None, "PIL.Image": None}):
            with patch("builtins.__import__", side_effect=fake_import):
                with self.assertRaises(DocumentValidationError) as ctx:
                    parse_uploaded_document("photo.png", b"\x89PNG\r\n\x1a\n1234")
        self.assertEqual(ctx.exception.code, "missing_dependency")
        self.assertEqual(ctx.exception.status_code, 501)

    def test_builtin_read_rejects_limit_zero(self):
        from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
        from agent_runtime.framework.tools.registry import ToolRegistry

        registry = ToolRegistry()
        store = MagicMock()
        register_immutable_builtin_tools(registry, store)
        read_spec = registry.get("read")
        ctx = ExecutionContext(
            trace_id="t1",
            thread_id="th1",
            auth_scope=AuthScope("u1"),
            request_id="req1",
        )
        res = asyncio.run(read_spec.handler({"path": "notes.md", "limit": 0}, ctx))
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "invalid_args")

    def test_subagent_profile_model_name_resolves_its_own_budget(self):
        from agent_runtime.framework.tools.subagent import SubAgentProfile, run_readonly_subagent

        captured_budgets = []

        async def fake_loop(ctx, generate, dispatch, **_):
            await generate(1, False, False)
            return Message("assistant", "done"), [], 1

        def fake_assemble(*, recent_messages, budget=None, **_):
            captured_budgets.append(budget)
            return list(recent_messages), {"input_tokens_est": 10}

        profile = SubAgentProfile(
            subagent_name="vl_reader",
            description="vision reader",
            system_prompt="read",
            allowed_tools=("read",),
            model_name="qwen3-vl-plus",
        )
        parent_ctx = ExecutionContext(
            trace_id="t1",
            thread_id="th1",
            auth_scope=AuthScope("u1"),
            request_id="req1",
            model_name="qwen-max",
        )
        gateway = MagicMock()
        gateway.registry = MagicMock()
        gateway.middlewares = None
        gateway.access_controller = None

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_MAX_WINDOW_TOKENS", None)
            with patch("agent_runtime.framework.tools.subagent.run_model_tool_loop", side_effect=fake_loop):
                with patch("agent_runtime.framework.tools.subagent.assemble_before_model", side_effect=fake_assemble):
                    with patch("agent_runtime.framework.tools.subagent.filter_visible_tools", new=AsyncMock(return_value=[])):
                        with patch("agent_runtime.framework.tools.subagent.run_bounded_model_step", new=AsyncMock(return_value=Message("assistant", "ok"))):
                            asyncio.run(
                                run_readonly_subagent(
                                    profile=profile,
                                    goal="inspect",
                                    parent_ctx=parent_ctx,
                                    model_client=MagicMock(),
                                    tool_gateway=gateway,
                                    obs=None,
                                    budget=ContextBudget.for_model("qwen-max"),
                                )
                            )
        self.assertEqual(len(captured_budgets), 1)
        self.assertEqual(captured_budgets[0].max_window_tokens, 256000)

    def test_gateway_write_dispatch_lookup_error_returns_tool_result(self):
        from agent_runtime.framework.tools.gateway import ToolGateway
        from agent_runtime.framework.tools.registry import ToolRegistry, ToolSpec

        registry = ToolRegistry()
        called = False

        async def write_handler(args, ctx):
            nonlocal called
            called = True
            return "ok"

        registry.register(
            ToolSpec(
                name="mutate",
                description="write",
                required_args=("x",),
                allowed_args=("x",),
                risk_level=RiskLevel.WRITE,
                handler=write_handler,
            )
        )
        store = MagicMock()
        store.record_write_dispatch.side_effect = LookupError("找不到写入工具对应的调用记录")
        gateway = ToolGateway(store, registry)
        ctx = ExecutionContext(
            trace_id="t1",
            thread_id="th1",
            auth_scope=AuthScope("u1"),
            request_id="req1",
            run_id="run-1",
        )
        res = asyncio.run(gateway.execute_one(ToolCall(id="c1", name="mutate", args={"x": "1"}), ctx))
        self.assertFalse(called)
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "write_dispatch_unrecorded", res.content)

    def test_graceful_shutdown_reverts_unconsumed_approval_resume_to_paused(self):
        from agent_runtime.framework.agent.app import AgentRuntimeApp

        app = object.__new__(AgentRuntimeApp)
        app._stopping = False
        app.obs = None
        app._dispatch_event = AsyncMock()
        app.store = MagicMock()
        app.run_service = MagicMock()
        app.run_service.get_run_by_id.return_value = RunRecord(
            run_id="run-1",
            thread_id="th-1",
            actor_id="u1",
            trace_id="tr-1",
            request_id="req-1",
            status="running",
            model_name="qwen3.7-plus",
        )
        app.run_service.is_cancelled.return_value = False
        app.store.get_approval_ticket.return_value = ApprovalTicket(
            review_id="rev-1",
            thread_id="th-1",
            actor_id="u1",
            op_key="op-1",
            tool_name="pay",
            args_hash="abc",
            summary={},
            expires_at=9999999999.0,
            decision="approved",
            consumed_at=None,
            run_id="run-1",
        )

        async def cancelling_loop(ctx, *, resume=False):
            app._stopping = True
            raise asyncio.CancelledError("shutdown")

        app.execute_loop = cancelling_loop

        ctx = ExecutionContext(
            trace_id="tr-1",
            thread_id="th-1",
            auth_scope=AuthScope("u1"),
            request_id="req-1",
            run_id="run-1",
        )
        with patch("agent_runtime.framework.agent.runner.trace_phase") as mock_tp:
            mock_tp.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
            mock_tp.return_value.__aexit__ = AsyncMock(return_value=False)
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(app.execute_run_state(ctx, review_id="rev-1"))

        app.store.finish_approval_resume.assert_called_once_with("run-1", "rev-1", "paused", "rev-1")

    def test_upstream_llm_circuit_breaker_opens_and_recovers(self):
        from agent_runtime.framework.core.capacity import CapacityExceeded
        from agent_runtime.framework.core.config import ModelSettings
        from agent_runtime.infra.llm.provider import OpenAICompatibleProvider

        class FailingStream:
            def __init__(self, exc):
                self.exc = exc

            async def __aenter__(self):
                raise self.exc

            async def __aexit__(self, *args):
                return False

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def stream(self, *args, **kwargs):
                self.calls += 1
                return FailingStream(TimeoutError("upstream timeout"))

        # Ensure httpx.TimeoutException matches TimeoutError in both real and stubbed envs.
        import httpx

        class TimeoutClient(FakeClient):
            def stream(self, *args, **kwargs):
                self.calls += 1
                return FailingStream(httpx.TimeoutException("upstream timeout"))

        client = TimeoutClient()
        provider = OpenAICompatibleProvider(
            client,
            obs=None,
            settings=ModelSettings(api_key="sk-test"),
            max_retries=0,
            circuit_failure_threshold=2,
            circuit_cooldown_sec=30.0,
        )
        ctx = ExecutionContext(
            trace_id="tr-cb",
            thread_id="th-cb",
            auth_scope=AuthScope("u1"),
            request_id="req-cb",
        )
        msgs = [Message("user", "hi")]

        # First two upstream timeouts trip the breaker.
        with self.assertRaises(httpx.TimeoutException):
            asyncio.run(provider.generate(messages=msgs, tool_specs=[], ctx=ctx))
        with self.assertRaises(httpx.TimeoutException):
            asyncio.run(provider.generate(messages=msgs, tool_specs=[], ctx=ctx))
        self.assertEqual(client.calls, 2)

        # Third call fails fast with CapacityExceeded without hitting the network.
        with self.assertRaises(CapacityExceeded):
            asyncio.run(provider.generate(messages=msgs, tool_specs=[], ctx=ctx))
        self.assertEqual(client.calls, 2)

        # After cooldown elapses, probe is allowed again.
        provider._circuit._open_until = 0.0
        with self.assertRaises(httpx.TimeoutException):
            asyncio.run(provider.generate(messages=msgs, tool_specs=[], ctx=ctx))
        self.assertEqual(client.calls, 3)

    def test_build_agent_loop_returns_agent_turn_executor(self):
        from agent_runtime.framework.core.workflow import AgentTurnExecutor, build_agent_loop

        executor = build_agent_loop(store=MagicMock(), obs=None, model=MagicMock(), gateway=MagicMock())
        self.assertIsInstance(executor, AgentTurnExecutor)


if __name__ == "__main__":
    unittest.main()
