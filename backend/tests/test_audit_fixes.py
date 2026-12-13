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
    _fake_httpx.HTTPStatusError = type("HTTPStatusError", (Exception,), {})
    _fake_httpx.NetworkError = type("NetworkError", (Exception,), {})
    _fake_httpx.RemoteProtocolError = type("RemoteProtocolError", (Exception,), {})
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
                parameters_schema={
                    "type": "object",
                    "properties": {"x": {"type": "string"}},
                    "required": ["x"],
                    "additionalProperties": False,
                },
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

    def test_agent_turn_executor_instantiation(self):
        from agent_runtime.framework.core.workflow import AgentTurnExecutor

        executor = AgentTurnExecutor(store=MagicMock(), obs=None, model=MagicMock(), gateway=MagicMock())
        self.assertIsInstance(executor, AgentTurnExecutor)

    def test_builtin_read_query_scans_full_document_and_reports_pdf_pages(self):
        from agent_runtime.framework.core.contracts import WorkspaceFileRecord
        from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
        from agent_runtime.framework.tools.registry import ToolRegistry

        long_pdf = (
            "[Page 1/20]\n"
            + ("普通条款内容。" * 500)
            + "第一处违约条款：逾期支付按日万分之五计息。\n"
            + "[Page 18/20]\n"
            + ("其他业务说明。" * 500)
            + "第二处违约责任：单方解约需赔偿总额 10%。\n"
        )
        meta = WorkspaceFileRecord(
            thread_id="th1",
            logical_path="uploads/contract.pdf",
            version=1,
            oss_key="k1",
            sha256="a" * 64,
            size_bytes=len(long_pdf),
            content_type="application/pdf",
        )
        store = MagicMock()
        store.read_workspace_file.return_value = (long_pdf, meta, None)
        registry = ToolRegistry()
        register_immutable_builtin_tools(registry, store)
        read_spec = registry.get("read")
        ctx = ExecutionContext(trace_id="t1", thread_id="th1", auth_scope=AuthScope("u1"), request_id="r1")

        out = asyncio.run(read_spec.handler({"path": "uploads/contract.pdf", "query": "违约"}, ctx)).content
        self.assertIn("matches=2", out)
        self.assertIn("page=1", out)
        self.assertIn("page=18", out)
        self.assertIn("offset=", out)
        self.assertIn("万分之五", out)
        self.assertIn("单方解约", out)

        miss = asyncio.run(read_spec.handler({"path": "uploads/contract.pdf", "query": "不存在的词"}, ctx)).content
        self.assertIn("matches=0", miss)

    def test_micro_compaction_clears_old_large_tool_outputs_but_keeps_recent(self):
        from agent_runtime.framework.context.memory import assemble_before_model

        budget = ContextBudget(max_window_tokens=4096, reserve_output_tokens=512)
        old_big = "旧合同正文。" * 400
        recent_big = "最新查询结果。" * 200
        msgs = [
            Message("user", "第1轮：看合同"),
            Message("assistant", "", tool_calls=[ToolCall("c1", "read", {"path": "a.txt"})]),
            Message("tool", old_big, tool_call_id="c1", name="read"),
            Message("assistant", "合同已看"),
            Message("user", "第2轮：查另一份"),
            Message("assistant", "", tool_calls=[ToolCall("c2", "read", {"path": "b.txt"})]),
            Message("tool", recent_big, tool_call_id="c2", name="read"),
            Message("assistant", "已查完"),
            Message("user", "第3轮：继续追问"),
        ]
        assembled, stats = assemble_before_model(
            system_prompt="sys", summary_text="", recent_messages=msgs, budget=budget
        )
        self.assertEqual(stats["micro_compacted_tools"], 1)
        tool_msgs = [m for m in assembled if m.role == "tool"]
        self.assertEqual(len(tool_msgs), 2)
        self.assertIn("已省略早期工具输出: read", tool_msgs[0].content)
        self.assertEqual(tool_msgs[1].content, recent_big)

    def test_builtin_read_file_not_found_lists_available_files(self):
        from agent_runtime.framework.core.contracts import WorkspaceFileRecord
        from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
        from agent_runtime.framework.tools.registry import ToolRegistry

        store = MagicMock()
        store.read_workspace_file.return_value = (None, None, "file_not_found")
        store.list_workspace_files.return_value = [
            WorkspaceFileRecord("th1", "uploads/q3.pdf", 1, "k1", "a" * 64, 100),
            WorkspaceFileRecord("th1", "reports/summary.md", 1, "k2", "b" * 64, 50),
        ]
        registry = ToolRegistry()
        register_immutable_builtin_tools(registry, store)
        ctx = ExecutionContext(trace_id="t1", thread_id="th1", auth_scope=AuthScope("u1"), request_id="r1")

        res = asyncio.run(registry.get("read").handler({"path": "q3.pdf"}, ctx))
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "file_not_found")
        self.assertIn("uploads/q3.pdf", res.content)
        self.assertIn("reports/summary.md", res.content)

    def test_builtin_write_partial_edit_unique_missing_and_ambiguous(self):
        from agent_runtime.framework.core.contracts import WorkspaceFileRecord
        from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
        from agent_runtime.framework.tools.registry import ToolRegistry

        doc = "# 报告\n第一段：总金额 100 元。\n第二段：重复文本 重复文本。\n"
        text_meta = WorkspaceFileRecord("th1", "reports/r.md", 1, "k1", "a" * 64, len(doc), "text/markdown; charset=utf-8")
        store = MagicMock()
        store.read_workspace_file.return_value = (doc, text_meta, None)
        store.write_workspace_file.return_value = WorkspaceFileRecord(
            "th1", "reports/r.md", 2, "k2", "c" * 64, 60
        )
        registry = ToolRegistry()
        register_immutable_builtin_tools(registry, store)
        write_fn = registry.get("write").handler
        ctx = ExecutionContext(trace_id="t1", thread_id="th1", auth_scope=AuthScope("u1"), request_id="r1")

        ok_res = asyncio.run(write_fn({"path": "reports/r.md", "old_text": "100 元", "new_text": "120 元"}, ctx))
        self.assertTrue(ok_res.ok)
        written_content = store.write_workspace_file.call_args.args[2]
        self.assertIn("120 元", written_content)
        self.assertNotIn("100 元", written_content)

        miss = asyncio.run(write_fn({"path": "reports/r.md", "old_text": "不存在", "new_text": "x"}, ctx))
        self.assertFalse(miss.ok)
        self.assertEqual(miss.error_code, "edit_not_found")

        ambig = asyncio.run(write_fn({"path": "reports/r.md", "old_text": "重复文本", "new_text": "x"}, ctx))
        self.assertFalse(ambig.ok)
        self.assertEqual(ambig.error_code, "edit_ambiguous")

        pdf_meta = WorkspaceFileRecord("th1", "uploads/a.pdf", 1, "k3", "d" * 64, 100, "application/pdf")
        store.read_workspace_file.return_value = (doc, pdf_meta, None)
        binary_err = asyncio.run(write_fn({"path": "uploads/a.pdf", "old_text": "100 元", "new_text": "120 元"}, ctx))
        self.assertFalse(binary_err.ok)
        self.assertEqual(binary_err.error_code, "invalid_args")

    def test_run_token_budget_shared_with_subagent_and_enforces_convergence(self):
        from agent_runtime.framework.core.workflow import AgentTurnExecutor
        from agent_runtime.framework.tools.gateway import ToolGateway
        from agent_runtime.framework.tools.registry import ToolRegistry, ToolSpec

        ctx = ExecutionContext(
            trace_id="tr-tok",
            thread_id="th-tok",
            auth_scope=AuthScope("u1"),
            request_id="req-tok",
            run_token_budget=100,
        )
        sub = ctx.derive_subagent(agent_name="helper", allowed_tools=("read",), parent_span_id="sp1")
        sub.record_run_tokens(120)
        self.assertEqual(ctx.run_tokens_used, 120)
        self.assertTrue(ctx.token_budget_exceeded())

        # When budget is already exceeded, AgentTurnExecutor forces final step (tool_choice='none' + strips tool calls).
        seen_tool_choices = []

        class StubModel:
            async def generate(self, *, messages, tool_specs, ctx, tool_choice=None):
                seen_tool_choices.append(tool_choice)
                return Message("assistant", "", tool_calls=[ToolCall("c_extra", "ping", {})])

        registry = ToolRegistry()
        registry.register(ToolSpec(name="ping", description="p", handler=lambda a, c: "pong"))
        store = MagicMock()
        store.latest_attachment_hashes.return_value = {}
        store.get_summary.return_value = ("", 0)
        store.list_recent_messages.return_value = [Message("user", "hi")]
        gateway = ToolGateway(store, registry)
        executor = AgentTurnExecutor(store=store, obs=None, model=StubModel(), gateway=gateway, max_steps=10)
        res = asyncio.run(executor(ctx))
        self.assertEqual(seen_tool_choices, ["none"])
        self.assertEqual(res["step"], 1)
        self.assertIn("预算上限", res["final_answer"])
        self.assertGreaterEqual(res["tokens_used"], 120)

    def test_ask_user_pauses_with_clarification_summary_and_returns_answer_on_resume(self):
        import json as _json
        from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
        from agent_runtime.framework.tools.gateway import ApprovalRequired, ToolGateway
        from agent_runtime.framework.tools.registry import ToolRegistry

        registry = ToolRegistry()
        store = MagicMock()
        register_immutable_builtin_tools(registry, store)
        gateway = ToolGateway(store, registry)
        ctx = ExecutionContext(
            trace_id="tr-ask",
            thread_id="th-ask",
            auth_scope=AuthScope("u1"),
            request_id="req-ask",
            run_id="run-ask",
        )
        call = ToolCall(
            id="tc_ask_1",
            name="ask_user",
            args={"question": "查询哪个大区？", "options": ["华东区", "华北区"]},
        )

        # Phase 1: pending ticket triggers ApprovalRequired with clarification metadata.
        def fake_create(_ctx, op_key, tool_name, digest, summary):
            return ApprovalTicket(
                review_id="rev-ask",
                thread_id="th-ask",
                actor_id="u1",
                op_key=op_key,
                tool_name=tool_name,
                args_hash=digest,
                summary=summary,
                expires_at=9999999999.0,
                decision="pending",
                run_id="run-ask",
            )

        store.get_or_create_approval.side_effect = fake_create
        with self.assertRaises(ApprovalRequired) as exc_ctx:
            asyncio.run(gateway.execute_one(call, ctx))
        ticket = exc_ctx.exception.ticket
        self.assertEqual(ticket.summary["kind"], "clarification")
        self.assertEqual(ticket.summary["question"], "查询哪个大区？")
        self.assertEqual(ticket.summary["options"], ["华东区", "华北区"])

        # Phase 2: approved ticket carries user's choice in `reason`, returned to model as JSON.
        approved_ticket = ApprovalTicket(
            review_id="rev-ask",
            thread_id="th-ask",
            actor_id="u1",
            op_key=ticket.op_key,
            tool_name="ask_user",
            args_hash=ticket.args_hash,
            summary=ticket.summary,
            expires_at=9999999999.0,
            decision="approved",
            approver_id="u1",
            reason="华东区",
            run_id="run-ask",
        )
        store.get_or_create_approval.side_effect = None
        store.get_or_create_approval.return_value = approved_ticket
        store.consume_approval.return_value = None
        store.record_write_dispatch.return_value = True

        res = asyncio.run(gateway.execute_one(call, ctx))
        self.assertTrue(res.ok)
        payload = _json.loads(res.content)
        self.assertEqual(payload["question"], "查询哪个大区？")
        self.assertEqual(payload["answer"], "华东区")

    def test_trace_phase_resume_parents_child_spans_under_approval_resume(self):
        from agent_runtime.framework.core.workflow import trace_phase

        store = MagicMock()
        store.list_spans.return_value = []
        ctx = ExecutionContext(
            trace_id="tr-res",
            thread_id="th-res",
            auth_scope=AuthScope("u1"),
            request_id="req-res",
            parent_span_id="tr-res_root",
        )

        async def _run():
            async with trace_phase(store, ctx, 1000, obs=None, is_resume=True) as phase:
                self.assertEqual(phase.operation_name, "approval_resume")
                self.assertEqual(phase.parent_span_id, "tr-res_root")
                self.assertEqual(ctx.parent_span_id, phase.span_id)
            self.assertEqual(ctx.parent_span_id, "tr-res_root")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
