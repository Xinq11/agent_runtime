"""Request admission and task ownership across SDK, SSE and approval resume."""
import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from agent_runtime import AgentRuntimeApp, ApprovalDecision, AuthScope, Message, RiskLevel, RunRecord, ToolCall, tool
from agent_runtime.api.chat_stream import chat_sse
from agent_runtime.api.schemas import ChatRequest
from agent_runtime.framework.core.runs import RunConflictError, RunStateError

try:
    from tests._pg_harness import reset_test_db
except ImportError:
    from _pg_harness import reset_test_db


class TestRunLifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = reset_test_db()
        self.scope = AuthScope("u_alice", ("employee",))

    async def test_concurrent_sdk_and_http_retries_share_one_write(self):
        started, release = asyncio.Event(), asyncio.Event()
        writes = []

        @tool(risk_level=RiskLevel.WRITE)
        async def create_ticket(title: str) -> str:
            """Create one external ticket."""
            writes.append(title)
            started.set()
            await release.wait()
            return "created"

        class Model:
            async def generate(self, *, messages, tool_specs, ctx):
                if messages[-1].role == "tool":
                    return Message("assistant", "done")
                return Message("assistant", "", tool_calls=[ToolCall("call1", "create_ticket", {"title": "demo"})])

        app = AgentRuntimeApp(store=self.store, tools=[create_ticket], model=Model())
        req = SimpleNamespace(headers={"X-User-Id": "u_alice", "X-User-Roles": "employee"},
                              app=SimpleNamespace(state=SimpleNamespace(runtime=app, obs=app.obs)))
        kwargs = dict(scope=self.scope, thread_id="thread", request_id="first")
        owner = asyncio.create_task(app.run_turn("file ticket", **kwargs))
        try:
            await asyncio.wait_for(started.wait(), 3)
            with self.assertRaises(RunConflictError):
                await app.run_turn("file ticket", **kwargs)
            for text in ("file ticket", "another ticket"):
                with self.assertRaises(HTTPException) as conflict:
                    await chat_sse(req, ChatRequest(message=text, thread_id="thread", request_id="first"))
                self.assertEqual(conflict.exception.status_code, 409)
        finally:
            release.set()
            result = await owner
        self.assertEqual(result["status"], "completed")
        self.assertEqual(writes, ["demo"])
        self.assertEqual([m.content for m in self.store.list_messages("thread") if m.role == "user"], ["file ticket"])
        await app.compactor.drain()

    async def test_independent_connections_admit_one_active_run(self):
        self.store.create_thread(self.scope, "thread", "demo")
        barrier = threading.Barrier(4)

        def submit(i):
            rec = RunRecord(f"r{i}", "thread", self.scope.user_id, f"t{i}", "same")
            barrier.wait(timeout=4)
            created, _ = self.store.create_run(rec, scope=self.scope)
            return created

        results = await asyncio.gather(*(asyncio.to_thread(submit, i) for i in range(4)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(self.store.rows("SELECT run_id FROM agent_runs")), 1)

    async def test_approval_resume_heartbeats_and_remote_abort_interrupts_wait(self):
        entered, heartbeat = asyncio.Event(), asyncio.Event()

        @tool(risk_level=RiskLevel.HIGH_RISK)
        async def dispatch() -> str:
            """Wait for a downstream system after approval."""
            entered.set()
            await asyncio.Event().wait()
            return "done"

        class Model:
            async def generate(self, **kwargs):
                return Message("assistant", "", tool_calls=[ToolCall("dispatch1", "dispatch", {})])

        app = AgentRuntimeApp(store=self.store, tools=[dispatch], model=Model())
        service = app.run_service
        service._heartbeat_interval_sec = 0.05
        args = dict(thread_id="thread", scope=self.scope, request_id="key")
        paused = await app.run_turn("dispatch", **args)
        run_id = paused["run_id"]
        with self.assertRaises(RunConflictError):
            await app.run_turn("dispatch", **args)
        with self.assertRaises(RunConflictError):
            await app.run_turn("changed", **args)
        decision = ApprovalDecision(paused["__interrupt__"][0]["review_id"], True, self.scope.user_id)
        loop = asyncio.get_running_loop()
        original = self.store.heartbeat_run

        def observe(rid):
            ok = original(rid)
            if ok:
                loop.call_soon_threadsafe(heartbeat.set)
            return ok

        with patch.object(self.store, "heartbeat_run", side_effect=observe):
            task = asyncio.create_task(app.resume_approval(thread_id="thread", decision=decision, scope=self.scope))
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(heartbeat.wait(), 3)
            # Another worker has the same database but cannot access this process's asyncio tasks.
            other = AgentRuntimeApp(store=self.store, model=Model())
            await other.abort_run(run_id=run_id, scope=self.scope)
            result = await asyncio.wait_for(asyncio.shield(task), 3)
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn(run_id, service._tasks)
        self.assertNotIn(run_id, service._heartbeats)
        with self.assertRaises(RunStateError):
            await app.resume_approval(thread_id="thread", decision=decision, scope=self.scope)

    async def test_restarted_workers_claim_single_ticket_before_writing(self):
        writes = []
        @tool(risk_level=RiskLevel.HIGH_RISK)
        async def submit():
            writes.append("recorded")
            return "confirmed"

        class Model:
            async def generate(self, *, messages, **kwargs):
                if messages[-1].role == "tool":
                    return Message("assistant", "confirmed")
                return Message("assistant", "", tool_calls=[ToolCall("one", "submit", {})])

        def new_worker():
            return AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
        paused = await new_worker().run_turn("submit", thread_id="thread", scope=self.scope)
        ticket = paused["__interrupt__"][0]
        decision = ApprovalDecision(ticket["review_id"], True, self.scope.user_id)
        async def resume():
            return await new_worker().resume_approval(thread_id="thread", decision=decision, scope=self.scope)
        results = await asyncio.gather(resume(), resume(), return_exceptions=True)
        self.assertEqual([r["status"] for r in results if isinstance(r, dict)], ["completed"])
        self.assertEqual(sum(isinstance(r, RunStateError) for r in results), 1)
        self.assertEqual(writes, ["recorded"])

    async def test_abandoned_approval_claim_releases_session_without_replaying_side_effect(self):
        @tool(risk_level=RiskLevel.HIGH_RISK)
        async def submit():
            self.fail("the interrupted business write must not be retried")
        class Model:
            async def generate(self, **kwargs):
                return Message("assistant", "", tool_calls=[ToolCall("one", "submit", {})])
        app = AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
        paused = await app.run_turn("submit", thread_id="thread", scope=self.scope)
        decision = ApprovalDecision(paused["__interrupt__"][0]["review_id"], True, self.scope.user_id)
        self.store.begin_approval_resume(paused["run_id"], decision)
        self.assertEqual(app.run_service.reap_stale_runs(stale_after_sec=0), 1)
        self.assertIsNone(self.store.get_active_run("thread"))
        with self.assertRaises(RunStateError):
            await app.resume_approval(thread_id="thread", decision=decision, scope=self.scope)

    async def test_blocked_admission_does_not_block_independent_run_or_abort(self):
        import time

        app = AgentRuntimeApp(store=self.store)
        for tid in ("blocked", "independent"):
            self.store.create_thread(self.scope, tid, tid)
        locked, release = threading.Event(), threading.Event()

        def hold_lock():
            with self.store.transaction() as cur:
                cur.execute("SELECT 1 FROM agent_threads WHERE thread_id='blocked' FOR UPDATE")
                locked.set()
                release.wait(8)

        holder = asyncio.create_task(asyncio.to_thread(hold_lock))
        blocked = None
        entered = threading.Event()
        create_run = self.store.create_run

        def observe(rec, **kwargs):
            if rec.thread_id == "blocked":
                entered.set()
            return create_run(rec, **kwargs)

        try:
            self.assertTrue(await asyncio.to_thread(locked.wait, 3))
            with patch.object(self.store, "create_run", side_effect=observe):
                start = time.monotonic()
                blocked = asyncio.create_task(app.prepare_turn_run("A", scope=self.scope, thread_id="blocked"))
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                _, independent = await app.prepare_turn_run("B", scope=self.scope, thread_id="independent")
                aborted = await app.abort_run(scope=self.scope, run_id=independent.run_id)
                self.assertEqual(aborted.status, "cancelled")
                self.assertFalse(blocked.done())
                self.assertLess(time.monotonic() - start, 4)
        finally:
            release.set()
            await holder
            if blocked:
                await blocked
