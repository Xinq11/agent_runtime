"""Cross-step regressions involving the SDK, PostgreSQL and model inputs."""

from types import SimpleNamespace
import unittest

from agent_runtime import (
    AgentMiddleware, AgentRuntimeApp, ApprovalDecision, AuthScope, ExecutionContext,
    Message, RiskLevel, ToolCall, ToolResult, tool,
)
from agent_runtime.api.chat_stream import get_run
from agent_runtime.framework.context.compaction import _summarize
from agent_runtime.framework.core.runs import ApprovalExpiredError
from tests._pg_harness import EchoTestModel, reset_test_db


class TurnConsistencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = reset_test_db()
        self.scope = AuthScope("owner")

    def app(self, model, **kwargs):
        app = AgentRuntimeApp(store=self.store, model=model, **kwargs)
        self.addAsyncCleanup(app.shutdown)
        return app

    async def resume(self, app, result, approved=True):
        ticket, = result["__interrupt__"]
        return await app.resume_approval(
            thread_id=result["thread_id"], scope=self.scope,
            decision=ApprovalDecision(ticket["review_id"], approved, "owner", "answer"),
        )

    async def test_redaction_covers_followup_and_summary_but_preserves_display_text(self):
        seen = []

        class Mask(AgentMiddleware):
            async def transform_user_input(self, text, ctx):
                return "masked:" + text.replace("PRIVATE", "***")

        async def generate(*, messages, ctx, **kwargs):
            seen.append([m.content for m in messages if m.role == "user"])
            return Message("assistant", "ok")

        app = self.app(SimpleNamespace(generate=generate), middlewares=[Mask()])
        await app.run_turn("PRIVATE", thread_id="mask")
        await app.run_turn("next", thread_id="mask")
        _, _, history = await app.compactor.load("mask")
        await _summarize("", history, app.model, ExecutionContext("t", "mask", self.scope, "r"), app.budget)
        self.assertEqual(self.store.list_messages("mask")[0].content, "PRIVATE")
        self.assertEqual(seen[:2], [["masked:***"], ["masked:***", "masked:next"]])
        self.assertIn("masked:***", seen[-1][0])
        self.assertNotIn("PRIVATE", str(seen))

    async def test_observer_cannot_mutate_model_or_next_observer(self):
        seen = []

        class Observe(AgentMiddleware):
            async def on_before_model(self, messages, ctx):
                seen.append(messages[-1].content)
                messages[-1].content = "changed"
                messages[-1].metadata["nested"] = True

        async def generate(*, messages, **kwargs):
            seen.append(messages[-1].content)
            self.assertNotIn("nested", messages[-1].metadata)
            return Message("assistant", "ok")

        await self.app(SimpleNamespace(generate=generate), middlewares=[Observe(), Observe()]).run_turn("original")
        self.assertEqual(seen, ["original"] * 3)

    async def test_observer_failure_is_traced_before_inference(self):
        class Reject(AgentMiddleware):
            async def on_before_model(self, messages, ctx):
                raise ValueError("audit denied")

        app = self.app(EchoTestModel(), middlewares=[Reject()])
        ctx = ExecutionContext("audit-trace", "audit-thread", self.scope, "audit-request")
        with self.assertRaisesRegex(ValueError, "audit denied"):
            await app.run_turn("hello", ctx=ctx)
        spans = {s.operation_name: s.status for s in self.store.list_spans(ctx.trace_id)}
        self.assertEqual(spans["before_model"], "error")
        self.assertNotIn("model#1", spans)

    async def test_mixed_writes_pause_in_order_and_rejection_stops_later_writes(self):
        effects = []

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def submit():
            effects.append("submit")
            return "ok"

        @tool(risk_level=RiskLevel.WRITE)
        def publish():
            effects.append("publish")
            return "ok"

        def route(ctx, text, results, names):
            if results:
                self.assertEqual([r.name for r in results], ["submit", "publish"])
                return Message("assistant", "done")
            return Message("assistant", "", [ToolCall("1", "submit"), ToolCall("2", "publish")])

        app = self.app(EchoTestModel(route), tools=[submit, publish])
        for approve in (False, True):
            paused = await app.run_turn("go", scope=self.scope)
            self.assertEqual(effects, [])
            await self.resume(app, paused, approve)
            self.assertEqual(effects, ["submit", "publish"] if approve else [])

    async def test_failed_approved_call_blocks_both_write_levels_only_in_its_batch(self):
        effects = []

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def submit():
            effects.append("submit")
            return ToolResult("", "submit", "已明确拒绝", ok=False, error_code="denied")

        @tool
        def inspect_status():
            effects.append("inspect")
            return "checked"

        @tool(risk_level=RiskLevel.WRITE)
        def publish():
            effects.append("publish")
            return "published"

        def route(ctx, text, results, names):
            if not results:
                return Message("assistant", "", [
                    ToolCall("1", "submit"), ToolCall("2", "inspect_status"),
                    ToolCall("3", "submit"), ToolCall("4", "publish"),
                ])
            if len(results) == 4:
                self.assertEqual([r.metadata["ok"] for r in results], [False, True, False, False])
                for result in results[2:]:
                    self.assertIn("previous_write_failed", result.content)
                return Message("assistant", "", [ToolCall("5", "publish")])
            return Message("assistant", "done")

        def new_app():
            return self.app(EchoTestModel(route), tools=[submit, inspect_status, publish])

        paused = await new_app().run_turn("submit", scope=self.scope)
        done = await self.resume(new_app(), paused)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(effects, ["submit", "inspect", "publish"])

    async def test_restart_keeps_per_run_budget_and_cumulative_usage(self):
        seen = []

        def route(ctx, text, results, names):
            seen.append((ctx.run_token_budget, ctx.run_tokens_used, bool(names)))
            if not results:
                return Message("assistant", "", [ToolCall("1", "ask_user", {"question": "when?"})])
            return Message("assistant", "done")

        ctx = ExecutionContext("t", "budget", self.scope, "r", run_token_budget=1)
        paused = await self.app(EchoTestModel(route)).run_turn("go", ctx=ctx)
        final = await self.resume(self.app(EchoTestModel(route)), paused)
        self.assertEqual(seen[-1], (1, paused["tokens_used"], False))
        self.assertGreater(final["tokens_used"], paused["tokens_used"])

    async def test_clarification_does_not_run_a_later_query_with_obsolete_parameters(self):
        queries = []

        @tool(risk_level=RiskLevel.READ)
        def search(term: str):
            queries.append(term)
            return term

        def route(ctx, text, results, names):
            if not results:
                return Message("assistant", "", [
                    ToolCall("q", "ask_user", {"question": "查哪个项目？"}),
                    ToolCall("r", "search", {"term": "old"}),
                ])
            if len(results) == 2:
                self.assertIn("deferred_until_clarification", results[-1].content)
                return Message("assistant", "", [ToolCall("r", "search", {"term": "answer"})])
            return Message("assistant", "done")

        app = self.app(EchoTestModel(route), tools=[search])
        await self.resume(app, await app.run_turn("query", scope=self.scope))
        self.assertEqual(queries, ["answer"])

    async def test_unanswered_expired_ticket_releases_files_but_saved_decision_is_protected(self):
        app = self.app(EchoTestModel(lambda *_: Message("assistant", "", [
            ToolCall("1", "ask_user", {"question": "when?"})])))
        for tid in ("pending", "accepted"):
            self.store.create_thread(self.scope, tid, tid)
            self.store.write_workspace_file(tid, "file", "data", actor_id="owner")
            paused = await app.run_turn("go", thread_id=tid, scope=self.scope)
            if tid == "pending":
                unanswered = paused
        accepted = paused["__interrupt__"][0]
        self.store.begin_approval_resume(paused["run_id"], ApprovalDecision(accepted["review_id"], True, "owner"))
        with self.store.transaction() as cur:
            cur.execute("UPDATE tool_approvals SET expires_at=now()")
            cur.execute("UPDATE workspace_files SET expires_at=now()")
        counts = self.store.reclaim_expired_data(batch_size=1)
        self.assertEqual(counts["workspace_files"], 1)
        self.assertIsNone(self.store.get_active_run("pending"))
        with self.assertRaises(ApprovalExpiredError):
            await self.resume(app, unanswered)
        self.assertIn("审批已过期", self.store.list_messages("pending")[-1].content)
        self.assertEqual(self.store.get_active_run("accepted").status, "paused")
        self.assertEqual(self.store.read_workspace_file("accepted", "file")[0], "data")

    async def test_trace_expiry_does_not_change_message_saved(self):
        app = self.app(EchoTestModel())
        result = await app.run_turn("saved")
        with self.store.transaction() as cur:
            cur.execute("UPDATE runtime_traces SET created_at=now()-interval '31 days'")
        self.assertEqual(self.store.reap_expired_traces(ttl_days=30), 1)
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=app)), headers={})
        self.assertTrue((await get_run(result["run_id"], req))["message_saved"])
        _, run = await app.prepare_turn_run(thread_id="empty")
        self.assertFalse((await get_run(run.run_id, req))["message_saved"])

    async def test_edit_never_silently_changes_a_different_revision(self):
        path = "uploads/a.txt"
        self.store.create_thread(self.scope, "edit", "edit")
        old = self.store.write_workspace_file("edit", path, "first foo", actor_id="owner")
        self.store.write_workspace_file("edit", path, "second foo", actor_id="owner")

        def route(ctx, text, results, names):
            if not results:
                return Message("assistant", "", [ToolCall("1", "read", {"path": path})])
            if len(results) == 1:
                self.assertIn("first foo", results[0].content)
                return Message("assistant", "", [ToolCall("2", "write", {
                    "path": path, "old_text": "foo", "new_text": "bar"})])
            return Message("assistant", results[-1].content)

        ctx = ExecutionContext("t", "edit", self.scope, "r", attachment_hashes={path: old.sha256})
        final = await self.app(EchoTestModel(route)).run_turn("edit", ctx=ctx)
        self.assertIn("version_conflict", final["final_answer"])
        self.assertEqual(self.store.read_workspace_file("edit", path)[0], "second foo")

    async def test_intervening_upload_while_paused_requires_reread_then_allows_sequential_edits(self):
        path = "uploads/a.txt"
        self.store.create_thread(self.scope, "changes", "changes")
        self.store.write_workspace_file("changes", path, "first foo", actor_id="owner")

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def confirm():
            return "ok"

        def edit(old, new):
            return ToolCall("w", "write", {"path": path, "old_text": old, "new_text": new})

        def route(ctx, text, results, names):
            if not results:
                return Message("assistant", "", [ToolCall("r", "read", {"path": path}),
                                                  ToolCall("c", "confirm"), edit("foo", "old")])
            if len(results) == 3:
                self.assertIn("version_conflict", results[-1].content)
                return Message("assistant", "", [ToolCall("r", "read", {"path": path, "version": "latest"}),
                                                  edit("foo", "bar"), edit("bar", "baz")])
            self.assertEqual(len(results), 6)
            self.assertTrue(all(r.metadata["ok"] for r in results[-3:]))
            return Message("assistant", "done")

        app = self.app(EchoTestModel(route), tools=[confirm])
        paused = await app.run_turn("edit", thread_id="changes", scope=self.scope)
        self.store.write_workspace_file("changes", path, "second foo", actor_id="owner")
        await self.resume(app, paused)
        self.assertEqual(self.store.read_workspace_file("changes", path)[0], "second baz")

    def test_expired_duplicate_hash_with_distinct_blobs_is_reclaimed(self):
        self.store.create_thread(self.scope, "same", "same")
        old, current = [self.store.write_workspace_file("same", "a", "same", actor_id="owner") for _ in range(2)]
        self.assertNotEqual(old.oss_key, current.oss_key)
        with self.store.transaction() as cur:
            cur.execute("UPDATE workspace_upload_versions SET expires_at=now()")
        self.assertEqual(self.store.reap_expired_upload_versions(), 1)
        with self.assertRaises(FileNotFoundError):
            self.store.oss.get_bytes(old.oss_key)
        self.assertEqual(self.store.oss.get_text(current.oss_key), "same")
