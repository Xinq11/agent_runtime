"""Request admission and task ownership across SDK, SSE and approval resume."""
import asyncio
import hashlib
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from agent_runtime import AgentRuntimeApp, ApprovalDecision, AuthScope, Message, RiskLevel, RunRecord, ToolCall, tool
from agent_runtime import ExecutionContext, ReconcileResult
from agent_runtime.framework.tools.gateway import ToolGateway, compute_op_key
from agent_runtime.api.chat_stream import chat_sse
from agent_runtime.api.schemas import ChatRequest
from agent_runtime.framework.core.runs import RunAlreadyStarted, RunConflictError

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
        kwargs = dict(scope=self.scope, request_id="first")
        # Race two first submissions, before either has a server-assigned thread ID.
        owners = [asyncio.create_task(app.run_turn("file ticket", **kwargs)) for _ in range(2)]
        try:
            await asyncio.wait_for(started.wait(), 3)
            done, _ = await asyncio.wait(owners, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            self.assertEqual(len(done), 1)
            replay = done.pop().result()
            self.assertEqual(replay["status"], "running")
            self.assertTrue(replay["replayed"])
            body = ChatRequest(message="file ticket", thread_id=replay["thread_id"], request_id="first")
            response = await chat_sse(req, body)
            self.assertEqual(json.loads(response.body), replay)
            with self.assertRaises(HTTPException) as conflict:
                await chat_sse(req, ChatRequest(message="different", thread_id=replay["thread_id"], request_id="first"))
            self.assertEqual(conflict.exception.status_code, 409)
        finally:
            release.set()
            results = await asyncio.gather(*owners)
        self.assertEqual({result["run_id"] for result in results}, {replay["run_id"]})
        finished = await app.run_turn("file ticket", **kwargs)
        self.assertEqual(finished, {**replay, "status": "completed"})
        history = self.store.list_messages(replay["thread_id"])
        self.assertEqual([m.content for m in history if m.role == "user"], ["file ticket"])
        self.assertEqual(writes, ["demo"])
        self.assertEqual(len(self.store.rows("SELECT run_id FROM agent_runs")), 1)
        await app.compactor.drain()

    async def test_independent_connections_race_and_old_keys_fail_closed(self):
        self.store.create_thread(self.scope, "thread", "demo")
        barrier = threading.Barrier(4)
        digest = hashlib.sha256(b"demo").hexdigest()

        def submit(i):
            rec = RunRecord(f"r{i}", "thread", self.scope.user_id, f"t{i}", "same")
            barrier.wait(timeout=4)
            try:
                created, _ = self.store.create_run(rec, request_hash=digest)
                self.assertTrue(created)
                return rec.run_id
            except RunAlreadyStarted as replay:
                return replay.run.run_id

        ids = await asyncio.gather(*(asyncio.to_thread(submit, i) for i in range(4)))
        self.assertEqual(len(set(ids)), 1)
        old = self.store.get_run(ids[0])
        self.store.record_turn_start(old.thread_id, old.trace_id, "demo")
        # Mimic a pre-migration run. Retry can only be accepted with verifiable original input.
        with self.store.transaction() as cur:
            cur.execute("UPDATE agent_runs SET status='completed',request_hash=NULL WHERE run_id=%s",
                        (old.run_id,))
        app = AgentRuntimeApp(store=self.store)
        args = dict(thread_id="thread", scope=self.scope, request_id="same")
        self.assertEqual((await app.run_turn("demo", **args))["run_id"], old.run_id)
        with self.assertRaises(RunConflictError):
            await app.run_turn("different", **args)
        with self.store.transaction() as cur:
            cur.execute("UPDATE session_messages SET metadata='{}' WHERE thread_id='thread'")
        with self.assertRaises(RunConflictError):
            await app.run_turn("demo", **args)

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
        self.assertEqual((await app.run_turn("dispatch", **args))["status"], "paused")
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
        self.assertEqual((await app.run_turn("dispatch", **args))["status"], "cancelled")

    async def test_crash_after_external_write_recovers_only_original_receipt(self):
        writes, lookups = [], []

        def reconcile(op_key, args, ctx):
            lookups.append(op_key)
            return ReconcileResult("done", "original receipt", receipt={"external_id": "A"})

        @tool(risk_level=RiskLevel.WRITE, reconcile=reconcile)
        def submit(title: str) -> str:
            """Submit an external order."""
            writes.append(title)
            return "accepted"

        app = AgentRuntimeApp(store=self.store, tools=[submit])
        ctx = ExecutionContext(trace_id="trace", thread_id="thread", request_id="request", auth_scope=self.scope)
        call = ToolCall("one", "submit", {"title": "A"})
        key = compute_op_key(ctx, call)
        with patch.object(self.store, "finish_tool_run", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                await app.gateway.execute_one(call, ctx)
        gateway = ToolGateway(store=self.store, registry=app.registry)
        self.assertEqual((await gateway.execute_one(call, ctx)).error_code, "running")
        with self.store.transaction() as cur:
            cur.execute("UPDATE tool_runs SET lease_until=now()-interval '1 second' WHERE op_key=%s", (key,))
        bad = await gateway.reconcile_tool_run(key, tool_name="submit", args={"title": "B"}, ctx=ctx)
        self.assertEqual(bad.error_code, "op_key_conflict")
        other = ExecutionContext("tr", "other", AuthScope("other"), "request")
        self.assertEqual((await gateway.reconcile_tool_run(
            key, tool_name="submit", args=call.args, ctx=other)).error_code, "op_key_conflict")
        result = await gateway.execute_one(call, ctx)
        cached = await gateway.reconcile_tool_run(key, tool_name="submit", args=call.args, ctx=ctx)
        self.assertEqual((result.content, cached.content), ("original receipt", "original receipt"))
        self.assertEqual(cached.metadata["receipt"], {"external_id": "A"})
        self.assertEqual((writes, lookups), (["A"], [key]))
        self.assertEqual(self.store.rows("SELECT receipt FROM tool_runs WHERE op_key=%s", (key,))[0]["receipt"],
                         {"external_id": "A"})

    async def test_restart_recovers_accepted_approval_before_and_after_graph_commit(self):
        writes = []

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def submit() -> str:
            """Submit after approval."""
            writes.append("submitted")
            return "receipt"

        class Model:
            async def generate(self, *, messages, **kwargs):
                if messages[-1].role == "tool":
                    return Message("assistant", "confirmed")
                return Message("assistant", "", tool_calls=[ToolCall("one", "submit", {})])

        def app(saver):
            return AgentRuntimeApp(store=self.store, tools=[submit], model=Model(), checkpointer=saver)

        for i, failure_at in enumerate(("before_graph", "before_receipt"), start=1):
            async with AsyncPostgresSaver.from_conn_string(self.store.dsn) as saver:
                await saver.setup()
                origin = app(saver)
                paused = await origin.run_turn("submit", thread_id=failure_at, scope=self.scope)
                decision = ApprovalDecision(paused["__interrupt__"][0]["review_id"], True, self.scope.user_id)
                if failure_at == "before_graph":
                    self.store.begin_approval_resume(paused["run_id"], decision, checkpoint_pending=True)
                    with self.store.transaction() as cur:
                        cur.execute("UPDATE tool_approvals SET expires_at=now() WHERE review_id=%s",
                                    (decision.review_id,))
                else:
                    with patch.object(self.store, "finish_approval_resume", side_effect=ConnectionError):
                        with self.assertRaises(ConnectionError):
                            await origin.resume_approval(thread_id=failure_at, decision=decision, scope=self.scope)
                self.assertEqual(origin.run_service.reap_stale_runs(stale_after_sec=0), 0)
            async with AsyncPostgresSaver.from_conn_string(self.store.dsn) as saver:
                restarted = app(saver)
                await restarted.recover_approval_resumes()
                self.assertEqual(self.store.get_run(paused["run_id"]).status, "completed")
                receipt = await restarted.resume_approval(thread_id=failure_at, decision=decision, scope=self.scope)
                self.assertEqual(receipt["final_answer"], "confirmed")
                self.assertEqual(len(writes), i)
                self.assertEqual(self.store.pending_approval_resumes(), [])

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
