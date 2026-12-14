"""Run against the installed core wheel in CI, without any extras or database."""

import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_runtime import (
    AgentMiddleware, AgentRuntimeApp, AuthScope, ExecutionContext, Message, MiddlewareChain,
    PgOssStore, StorageProtocol, ToolCall,
)


class CoreSdkTests(unittest.IsolatedAsyncioTestCase):
    async def test_observer_copies_isolate_nested_fields_and_empty_containers(self):
        source = [
            Message("assistant", "query", [ToolCall("id", "search", {"ids": [1]})],
                    metadata={"visuals": [{"page": 1}]}),
            Message("tool", "result"),
        ]
        observations = []

        class Observer(AgentMiddleware):
            async def on_before_model(self, messages, ctx):
                first, last = messages
                observations.append((first.content, first.tool_calls[0].name,
                                     list(first.tool_calls[0].args["ids"]), first.metadata["visuals"][0]["page"],
                                     len(last.tool_calls), len(last.metadata)))
                first.content = "changed"
                first.tool_calls[0].name = "changed"
                first.tool_calls[0].args["ids"].append(2)
                first.metadata["visuals"][0]["page"] = 2
                last.tool_calls.append(first.tool_calls.pop())
                last.metadata["changed"] = True

        ctx = ExecutionContext("trace", "thread", AuthScope(), "request")
        await MiddlewareChain([Observer(), Observer()]).run_on_before_model(source, ctx)
        self.assertEqual(observations, [("query", "search", [1], 1, 0, 0)] * 2)
        self.assertEqual(source[0].tool_calls, [ToolCall("id", "search", {"ids": [1]})])
        self.assertEqual(source[0].metadata, {"visuals": [{"page": 1}]})
        self.assertEqual(source[1], Message("tool", "result"))

    async def test_observers_see_final_notice_but_cannot_change_runtime_state(self):
        from agent_runtime.framework.core.model_step import model_step_options, run_bounded_model_step

        seen = []

        class Observer(AgentMiddleware):
            async def on_before_model(self, messages, ctx):
                seen.append((messages[-1].content, ctx.run_tokens_used, ctx.on_event, ctx.is_cancelled,
                             ctx.edit_hashes.get("path"), len(ctx.extra_contexts), len(ctx.auth_scope.attrs[0][1])))
                ctx.record_run_tokens(999)
                ctx.edit_hashes["path"] = "changed"
                ctx.extra_contexts.append("changed")
                ctx.auth_scope.attrs[0][1].append("changed")
                ctx.attachment_hashes.clear()

        for depth in (0, 1):
            ctx = ExecutionContext("trace", "thread", AuthScope(attrs=(("teams", []),)), "req",
                                   depth=depth, on_event=AsyncMock(), is_cancelled=lambda: False,
                                   attachment_hashes={"path": "original"})
            ctx.extra_contexts = ["context"]
            model = Mock(generate=AsyncMock(return_value=Message("assistant", "ok")))
            for opts in (model_step_options(model, [], retry=True),
                         model_step_options(model, [], final_notice="final step")):
                chain = MiddlewareChain([Observer(), Observer()])
                messages = await opts.prepare_messages([Message("user", "input")], ctx, chain)
                await run_bounded_model_step(model=model, messages=messages, options=opts, ctx=ctx,
                                             step=1, max_steps=2, already_retried=False,
                                             mw=chain)
                sent = model.generate.call_args.kwargs["messages"][-1].content
                self.assertEqual(sent, opts.notice.strip())
                self.assertEqual(seen, [(sent, 0, None, None, None, 1, 0)] * 2)
                seen.clear()
                self.assertEqual(ctx.extra_contexts, ["context"])
                self.assertEqual(ctx.attachment_hashes, {"path": "original"})
                self.assertEqual(ctx.run_tokens_used, 0)

    async def test_custom_store_completes_turn_without_postgres(self):
        store = Mock(spec_set=StorageProtocol)
        store.create_run.return_value = (True, None)
        store.get_run.side_effect = lambda run_id: store.create_run.call_args.args[0]
        store.get_summary.return_value = ("", 0)
        store.latest_attachment_hashes.return_value = {}
        store.list_context_messages.return_value = [Message("user", "hello")]
        model = Mock(config=None, generate=AsyncMock(return_value=Message("assistant", "world")))

        runtime = AgentRuntimeApp(store=store, model=model)
        self.addAsyncCleanup(runtime.shutdown)
        result = await runtime.run_turn("hello")

        self.assertEqual((result["status"], result["final_answer"]), ("completed", "world"))
        self.assertEqual(store.record_turn_start.call_args.args[2], "hello")
        self.assertEqual(store.save_turn_messages.call_args.args[2][0].content, "world")
        self.assertEqual(store.transition_run_status.call_args.kwargs["new_status"], "completed")

    def test_default_storage_explains_missing_extra(self):
        for missing in ("psycopg.rows", "psycopg_pool"):
            with patch.dict(sys.modules, {"psycopg.rows": Mock(), missing: None}):
                for factory in (PgOssStore, AgentRuntimeApp):
                    with self.subTest(missing=missing, factory=factory), self.assertRaisesRegex(
                        ImportError, r"agent-runtime\[postgres\]"
                    ):
                        factory()
