"""Request admission and task ownership across SDK, SSE and approval resume."""
import asyncio
from contextlib import asynccontextmanager
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from agent_runtime import AgentRuntimeApp, ApprovalDecision, AuthScope, ExecutionContext, Message, RiskLevel, RunRecord, ToolCall, tool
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

    async def test_approval_handoff_preserves_nesting_limits(self):
        observed = []
        @tool(risk_level=RiskLevel.HIGH_RISK)
        def confirm() -> str:
            return "ok"

        class Model:
            async def generate(self, *, ctx, messages, **kwargs):
                observed.append((ctx.depth, ctx.max_depth))
                if messages[-1].role == "tool":
                    return Message("assistant", "done")
                return Message("assistant", "", [ToolCall("confirm", "confirm", {})])

        scope = AuthScope("owner", allowed_tools=("confirm",))
        for depth, limit in [(0, 0), (1, 2)]:
            tid = f"nested-{depth}"
            ctx = ExecutionContext(tid, tid, scope, tid, depth=depth, max_depth=limit)
            first = AgentRuntimeApp(model=Model(), tools=[confirm], store=self.store)
            paused = await first.run_turn("confirm", ctx=ctx)
            resumed = AgentRuntimeApp(model=Model(), tools=[confirm], store=self.store)
            decision = ApprovalDecision(paused["__interrupt__"][0]["review_id"], True, scope.user_id)
            done = await resumed.resume_approval(thread_id=tid, scope=scope, decision=decision)
            self.assertEqual(done["status"], "completed")
            self.assertEqual(observed[-2:], [(depth, limit)] * 2)
            await resumed.compactor.drain()

    async def test_stale_compactor_returns_durable_summary_and_reports_skipped_write(self):
        from agent_runtime.framework.context.compaction import SessionCompactor
        from agent_runtime.framework.context.memory import ContextBudget
        from agent_runtime.infra.observability import ObservabilityHub

        tid = "summary-conflict"
        self.store.create_thread(self.scope, tid, tid)
        for trace in ("first", "second"):
            self.store.record_turn_start(tid, trace, trace)
        messages = self.store.list_messages(tid)
        obs = ObservabilityHub(self.store, emit_stdout_logs=False)
        compactor = SessionCompactor(self.store, None, ContextBudget(), obs=obs)
        ctx = ExecutionContext("trace", tid, self.scope, "req")
        winner = await compactor._fold(ctx, "", 0, messages[:1], persist=True)
        self.assertTrue(obs.recent_events[-1]["persisted"])
        stale = await compactor._fold(ctx, "", 0, messages, persist=True)
        self.assertFalse(obs.recent_events[-1]["persisted"])
        self.assertEqual(stale, winner)
        self.assertEqual(stale, self.store.get_summary(tid))

    async def test_abort_while_sync_write_is_in_flight_preserves_reconciliation_key(self):
        entered, release, committed = threading.Event(), threading.Event(), threading.Event()
        keys = []

        @tool(risk_level=RiskLevel.WRITE)
        def submit(ctx):
            keys.append(ctx.op_key)
            entered.set()
            if release.wait(5):
                committed.set()
            return "created"

        class Model:
            async def generate(self, **kwargs):
                return Message("assistant", "", tool_calls=[ToolCall("first", "submit", {}),
                                                           ToolCall("next", "submit", {})])

        app = AgentRuntimeApp(store=self.store, model=Model(), tools=[submit])
        run = asyncio.create_task(app.run_turn("提交", scope=self.scope, thread_id="inflight"))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            stopped = await app.abort_run(scope=self.scope, thread_id="inflight")
            self.assertEqual(stopped.status, "cancelled")
            first, pending = [m for m in self.store.list_messages("inflight") if m.role == "tool"]
            self.assertIn("write_outcome_unknown", first.content)
            self.assertEqual(first.metadata["op_key"], keys[0])
            self.assertIn(keys[0], first.content)
            self.assertNotIn("op_key", pending.metadata)
        finally:
            release.set()
            await run
        self.assertTrue(await asyncio.to_thread(committed.wait, 2))
        self.assertEqual(len(keys), 1)

    async def test_observer_failure_after_write_preserves_success_receipt(self):
        keys = []

        @tool(risk_level=RiskLevel.WRITE)
        def submit(ctx):
            keys.append(ctx.op_key)
            return "created"

        class Model:
            async def generate(self, *, messages, **kwargs):
                if messages[-1].role == "tool":
                    return Message("assistant", "done")
                return Message("assistant", "", tool_calls=[ToolCall("first", "submit", {})])

        async def listener(event):
            if event.event == "tool_status" and event.data.get("phase") == "done":
                raise OSError("observer offline")

        app = AgentRuntimeApp(store=self.store, model=Model(), tools=[submit], on_event=listener)
        original_span = app.obs.aspan

        @asynccontextmanager
        async def faulty_span(**kwargs):
            if kwargs["operation_name"] == "before_model":
                raise OSError("span enter offline")
            async with original_span(**kwargs) as span:
                yield span
            if kwargs["operation_name"] == "tool:submit":
                raise OSError("span export offline")

        app.obs.aspan = faulty_span
        with patch.object(app.obs, "log_event", side_effect=OSError("sink offline")), self.assertLogs(
            "agent_runtime", level="ERROR"
        ) as errors:
            run = await app.run_turn("提交", scope=self.scope, thread_id="observed")
        self.assertTrue(any("Could not start span before_model" in line for line in errors.output))
        self.assertTrue(any("Could not finish span tool:submit" in line for line in errors.output))
        self.assertTrue(any("Could not log tool_status" in line for line in errors.output))
        self.assertTrue(any("Event listener failed" in line for line in errors.output))
        self.assertEqual(run["status"], "completed")
        receipt, = [m for m in self.store.list_messages("observed") if m.role == "tool"]
        self.assertEqual((receipt.content, keys), ("created", [receipt.metadata["op_key"]]))
        await app.compactor.drain()

    async def test_approval_completes_when_trace_history_is_offline(self):
        from agent_runtime.api.state import runtime_state

        writes = []

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def submit(ctx):
            writes.append(ctx.op_key)
            return "receipt"

        class Model:
            async def generate(self, *, messages, **kwargs):
                if messages[-1].role == "tool":
                    return Message("assistant", "done")
                return Message("assistant", "", [ToolCall("one", "submit", {})])

        app = AgentRuntimeApp(store=self.store, model=Model(), tools=[submit])
        tid = "trace-offline"
        paused = await app.run_turn("submit", thread_id=tid, scope=self.scope)
        ticket = paused["__interrupt__"][0]
        trace = paused["trace_id"]
        def root():
            return next(span for span in self.store.list_spans(trace) if span.operation_name == "chat")
        before = root()
        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=app)),
                              headers={"X-User-Id": self.scope.user_id})
        decision = ApprovalDecision(ticket["review_id"], True, self.scope.user_id)
        with self.assertLogs("agent_runtime", level="ERROR"), \
             patch.object(self.store, "list_spans", side_effect=OSError("trace offline")), \
             patch.object(app.obs, "trace_logs", side_effect=OSError("logs offline")):
            snapshot = await runtime_state(req, thread_id=tid)
            self.assertEqual((snapshot["spans"], snapshot["events"]), ([], []))
            self.assertEqual(snapshot["active_run"]["status"], "paused")
            self.assertEqual(snapshot["approvals"][0]["review_id"], ticket["review_id"])
            result = await app.resume_approval(thread_id=tid, decision=decision, scope=self.scope)

        self.assertEqual((result["status"], result["final_answer"]), ("completed", "done"))
        self.assertEqual(self.store.get_run(paused["run_id"]).status, "completed")
        self.assertIsNotNone(self.store.get_approval_ticket(ticket["review_id"]).consumed_at)
        receipt, = [m for m in self.store.list_messages(tid) if m.role == "tool"]
        self.assertEqual((writes, receipt.content), ([ticket["op_key"]], "receipt"))
        self.assertEqual(root(), before)
        self.assertTrue(any(s.operation_name == "approval_resume" and s.status == "ok"
                            for s in self.store.list_spans(trace)))
        await app.compactor.drain()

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
        # Retry on another worker, after the active-run constraint no longer applies.
        restarted = AgentRuntimeApp(store=self.store, tools=[create_ticket], model=Model())
        with self.assertRaises(RunConflictError) as duplicate:
            await restarted.run_turn("file ticket", **kwargs)
        self.assertEqual(duplicate.exception.run_id, result["run_id"])
        with self.assertRaises(HTTPException) as duplicate_http:
            await chat_sse(req, ChatRequest(message="file ticket", thread_id="thread", request_id="first"))
        self.assertEqual(duplicate_http.exception.status_code, 409)
        self.assertEqual(duplicate_http.exception.headers["Location"], "../runs/" + result["run_id"])
        self.assertEqual(writes, ["demo"])
        self.assertEqual([m.content for m in self.store.list_messages("thread") if m.role == "user"], ["file ticket"])
        await app.compactor.drain()

    async def test_uncertain_write_stops_the_batch_and_preserves_history(self):
        from agent_runtime import WriteOutcomeUnknown

        release, written = threading.Event(), threading.Event()
        calls = []

        @tool(risk_level=RiskLevel.WRITE, timeout_sec=0.05)
        def dispatch(title: str):
            calls.append(title)
            release.wait(3)
            written.set()

        class Model:
            async def generate(self, **kwargs):
                return Message("assistant", "", tool_calls=[
                    ToolCall("a", "dispatch", {"title": "first"}),
                    ToolCall("b", "dispatch", {"title": "second"}),
                ])

        app = AgentRuntimeApp(store=self.store, tools=[dispatch], model=Model())
        try:
            with self.assertRaises(WriteOutcomeUnknown) as failure:
                await app.run_turn("dispatch", scope=self.scope, thread_id="slow", request_id="req")
            self.assertIn(failure.exception.op_key, str(failure.exception))
            rid = self.store.find_request_run_id(self.scope.user_id, "slow", "req")
            run = self.store.get_run(rid)
            self.assertEqual((run.status, run.error_detail), ("failed", str(failure.exception)))
            history = self.store.list_messages("slow")
            calls_in_batch = next(m.tool_calls for m in history if m.tool_calls)
            receipts = [m for m in history if m.role == "tool"]
            self.assertEqual([m.tool_call_id for m in receipts], [c.id for c in calls_in_batch])
            self.assertIn("write_outcome_unknown", receipts[0].content)
            with self.assertRaises(RunConflictError):
                await app.run_turn("dispatch", scope=self.scope, thread_id="slow", request_id="req")
        finally:
            release.set()
        self.assertTrue(await asyncio.to_thread(written.wait, 2))
        self.assertEqual(calls, ["first"])

    async def test_chained_approvals_start_individual_deadlines_and_reject_late_decisions(self):
        import httpx
        from fastapi import FastAPI
        from agent_runtime.api import approvals

        writes = []

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def submit(number: int):
            writes.append(number)
            return "saved"

        class Model:
            async def generate(self, **kwargs):
                return Message("assistant", tool_calls=[
                    ToolCall("a", "submit", {"number": 1}), ToolCall("b", "submit", {"number": 2})])

        app = AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
        api = FastAPI()
        api.include_router(approvals.router)
        api.state.runtime = app
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test",
                                     headers={"X-User-Id": self.scope.user_id}) as client:
            for approved in (True, False):
                tid = f"deadline-{approved}"
                paused = await app.run_turn("submit both", scope=self.scope, thread_id=tid)
                first, = paused["__interrupt__"]
                self.assertEqual(self.store.rows("SELECT review_id FROM tool_approvals WHERE thread_id=%s", (tid,)),
                                 [{"review_id": first["review_id"]}])
                resumed = await app.resume_approval(thread_id=tid, scope=self.scope,
                    decision=ApprovalDecision(first["review_id"], True, self.scope.user_id))
                second, = resumed["__interrupt__"]
                self.assertGreater(second["expires_at"], first["expires_at"])
                with self.store.transaction() as cur:
                    cur.execute("UPDATE tool_approvals SET expires_at=now() WHERE review_id=%s",
                                (second["review_id"],))
                resp = await client.post(f"/approvals/{second['review_id']}/resume/sse",
                                         json={"approved": approved, "thread_id": tid, "reason": "too late"})
                self.assertEqual(resp.status_code, 410, resp.text)
                self.assertIsNotNone(self.store.get_approval_ticket(first["review_id"]).consumed_at)
                ticket = self.store.get_approval_ticket(second["review_id"])
                self.assertEqual((ticket.decision, ticket.consumed_at, ticket.approver_id, ticket.reason),
                                 ("pending", None, None, ""))
                self.assertEqual(self.store.get_run(paused["run_id"]).status, "cancelled")
                receipts = [m for m in self.store.list_messages(tid) if m.role == "tool"]
                self.assertEqual([m.metadata["ok"] for m in receipts], [True, False])
                self.assertIn("审批已过期", receipts[1].content)
        # A fresh submission also releases an expired run when nobody clicked its ticket.
        tid = "expired-before-next-turn"
        stale = await app.run_turn("first turn", scope=self.scope, thread_id=tid)
        with self.store.transaction() as cur:
            cur.execute("UPDATE tool_approvals SET expires_at=now() WHERE run_id=%s", (stale["run_id"],))
        replacement = await app.run_turn("next turn", scope=self.scope, thread_id=tid)
        self.assertEqual(replacement["status"], "paused")
        self.assertEqual(self.store.get_run(stale["run_id"]).status, "cancelled")
        self.assertEqual(writes, [1, 1])

    async def test_http_approval_timeout_and_request_location(self):
        import json
        import httpx
        from fastapi import FastAPI
        from agent_runtime.api import approvals, chat_stream

        keys = []

        @tool(risk_level=RiskLevel.HIGH_RISK, timeout_sec=0.02)
        async def submit(ctx):
            keys.append(ctx.op_key)
            await asyncio.Event().wait()

        class Model:
            async def generate(self, **kwargs):
                return Message("assistant", "", tool_calls=[ToolCall("a", "submit", {})])

        runtime = AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
        api = FastAPI()
        api.include_router(chat_stream.router, prefix="/api/v1")
        api.include_router(approvals.router, prefix="/api/v1")
        api.state.runtime, api.state.obs = runtime, runtime.obs
        payload = {"message": "submit", "request_id": "same"}  # first turn without thread ID
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test",
                                     headers={"X-User-Id": self.scope.user_id}) as client:
            first = await client.post("/api/v1/chat/sse", json=payload)
            first.raise_for_status()
            events = [json.loads(l[5:]) for l in first.text.splitlines() if l.startswith("data:")]
            ticket = events[-1]["payload"]["interrupts"][0]
            with patch.object(self.store, "save_span", side_effect=OSError("span storage offline")), \
                 self.assertLogs("agent_runtime", level="ERROR"):
                resumed = await client.post(f"/api/v1/approvals/{ticket['review_id']}/resume/sse",
                                            json={"approved": True, "thread_id": ticket["thread_id"]})
            resumed.raise_for_status()
            self.assertIn("event: error", resumed.text)
            self.assertIn(keys[0], resumed.text)
            duplicate = await client.post("/api/v1/chat/sse", json=payload)
            self.assertEqual(duplicate.status_code, 409)
            original = await client.get(duplicate.url.join(duplicate.headers["location"]))
            original.raise_for_status()
            self.assertEqual(original.json()["run_id"], ticket["run_id"])
            self.assertEqual(original.json()["status"], "failed")
            self.assertIn(keys[0], original.json()["error_detail"])
            self.assertEqual(len(keys), 1)

    async def test_downstream_write_failures_keep_receipt_and_block_model_retry(self):
        import httpx
        from datetime import datetime
        from agent_runtime import ToolResult, WriteOutcomeUnknown, WriteReceiptError

        for mode, expected in (("remote", WriteOutcomeUnknown), ("reported", WriteOutcomeUnknown),
                               ("disconnect", WriteOutcomeUnknown), ("read_error", WriteOutcomeUnknown),
                               ("decode", WriteOutcomeUnknown), ("postprocess", WriteOutcomeUnknown),
                               ("returned_unknown", WriteOutcomeUnknown), ("returned_receipt", WriteReceiptError),
                               ("receipt", WriteReceiptError), ("encoding", WriteReceiptError)):
            with self.subTest(mode=mode):
                writes = []

                @tool(risk_level=RiskLevel.WRITE)
                def submit(ctx):
                    writes.append(ctx.op_key)
                    if mode == "remote":
                        raise httpx.ReadTimeout("waiting for receipt")
                    if mode == "reported":
                        raise WriteOutcomeUnknown("waiting for receipt", ctx.op_key)
                    if mode == "disconnect":
                        raise httpx.RemoteProtocolError("response closed")
                    if mode == "read_error":
                        raise httpx.ReadError("response reset")
                    if mode == "decode":
                        # The downstream accepted the write before decoding its HTTP receipt fails.
                        return httpx.Response(201, headers={"Content-Encoding": "gzip"}, content=b"broken").text
                    if mode == "postprocess":
                        raise ValueError("customer parser failed after commit")
                    if mode == "receipt":
                        raise WriteReceiptError("invalid downstream receipt", "customer-order-123")
                    if mode in ("returned_unknown", "returned_receipt"):
                        code = "write_outcome_unknown" if mode == "returned_unknown" else "write_receipt_error"
                        return ToolResult("", "", "回执待核对", ok=False, error_code=code,
                                          metadata={"op_key": "customer-order-123"})
                    return {"created_at": datetime.now()}

                class Model:
                    async def generate(self, **kwargs):
                        return Message("assistant", "", tool_calls=[ToolCall("a", "submit", {}), ToolCall("b", "submit", {})])

                app = AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
                with self.assertRaises(expected) as caught:
                    await app.run_turn("submit", thread_id=mode, scope=self.scope, request_id="req")
                self.assertEqual(len(writes), 1)
                key = "customer-order-123" if mode in ("receipt", "returned_unknown", "returned_receipt") else writes[0]
                self.assertEqual(caught.exception.op_key, key)
                self.assertIn(key, str(caught.exception))
                receipts = [m for m in self.store.list_messages(mode) if m.role == "tool"]
                self.assertIn("write_receipt_error" if expected is WriteReceiptError else "write_outcome_unknown", receipts[0].content)
                self.assertFalse(receipts[0].metadata["ok"])
                self.assertEqual(receipts[0].metadata["op_key"], key)
                if key != writes[0]:
                    self.assertEqual(receipts[0].metadata["idempotency_key"], writes[0])
                self.assertIn(key, receipts[0].content)
                rid = self.store.find_request_run_id(self.scope.user_id, mode, "req")
                self.assertIn(key, self.store.get_run(rid).error_detail)
                self.assertIn("[interrupted]", receipts[1].content)

    async def test_sdk_attachment_and_approval_resume_use_original_image(self):
        from io import BytesIO
        from PIL import Image
        from agent_runtime import ExecutionContext
        from agent_runtime.infra.llm.provider import OpenAICompatibleProvider
        from agent_runtime.infra.vision import image_data_url

        tid, path = "photos", "uploads/receipt.png"
        self.store.create_thread(self.scope, tid, "receipts")
        def upload(color):
            raw = BytesIO()
            Image.new("RGB", (16, 16), color).save(raw, format="PNG")
            rec = self.store.write_workspace_binary(
                tid, path, raw.getvalue(), extracted_text="[image]", is_binary=True,
                actor_id=self.scope.user_id, content_type="image/png",
            )
            return rec, image_data_url(raw.getvalue())

        original, expected_image = upload("red")
        draft, _ = upload("blue")
        images_seen = []
        provider = OpenAICompatibleProvider(None, None, store=self.store)

        @tool(risk_level=RiskLevel.HIGH_RISK)
        def approve_receipt():
            return "approved"

        class Model:
            async def generate(self, *, messages, ctx, **kwargs):
                wire = await provider._wire_messages(messages, ctx)
                images_seen.extend(block["image_url"]["url"] for msg in wire
                                   if isinstance(msg["content"], list) for block in msg["content"]
                                   if block["type"] == "image_url")
                if messages[-1].role == "tool":
                    return Message("assistant", "done")
                return Message("assistant", "", tool_calls=[ToolCall("approve", "approve_receipt")])

        app = AgentRuntimeApp(store=self.store, model=Model(), tools=[approve_receipt])
        ctx = ExecutionContext("trace", tid, self.scope, "req", attachment_hashes={path: original.sha256})
        paused = await app.run_turn("check this receipt", ctx=ctx)
        upload("green")
        upload("yellow")
        for key in (draft.oss_key, draft.extracted_oss_key):
            with self.assertRaises(FileNotFoundError):
                self.store.oss.get_bytes(key)
        ticket = paused["__interrupt__"][0]
        result = await app.resume_approval(thread_id=tid, scope=self.scope, decision=ApprovalDecision(
            review_id=ticket["review_id"], approved=True, approver_id=self.scope.user_id))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(images_seen, [expected_image, expected_image])
        await app.compactor.drain()

    async def test_receipt_storage_failure_preserves_key_and_stops_next_write(self):
        from agent_runtime import WriteOutcomeUnknown, WriteReceiptError

        for uncertain in (False, True):
            calls = []
            @tool(risk_level=RiskLevel.WRITE)
            def submit(ctx):
                calls.append(ctx.op_key)
                if uncertain:
                    raise WriteOutcomeUnknown("查业务回执", "downstream-123")
                return "submitted"

            class Model:
                async def generate(self, **kwargs):
                    return Message("assistant", "", [ToolCall("first", "submit"), ToolCall("second", "submit")])

            app = AgentRuntimeApp(store=self.store, model=Model(), tools=[submit])
            save = self.store.save_turn_messages
            def fail_receipt(tid, trace, messages, **kwargs):
                if messages[0].role == "tool":
                    raise OSError("receipt storage unavailable")
                return save(tid, trace, messages, **kwargs)

            tid = f"receipt-{uncertain}"
            with patch.object(self.store, "save_turn_messages", side_effect=fail_receipt):
                with self.assertRaises(WriteOutcomeUnknown if uncertain else WriteReceiptError) as caught:
                    await app.run_turn("submit both", scope=self.scope, thread_id=tid, request_id="req")
            key = "downstream-123" if uncertain else calls[0]
            self.assertEqual(len(calls), 1)
            self.assertEqual(caught.exception.op_key, key)
            rid = self.store.find_request_run_id(self.scope.user_id, tid, "req")
            self.assertIn(key, self.store.get_run(rid).error_detail)

    async def test_follow_up_reads_last_sent_revision_after_compaction(self):
        from agent_runtime import ExecutionContext
        tid, path = "followup", "uploads/note.txt"
        self.store.create_thread(self.scope, tid, "review")
        original = self.store.write_workspace_file(tid, path, "sent version", actor_id=self.scope.user_id)
        class Model:
            async def generate(self, *, messages, ctx, **kwargs):
                if ctx.request_id == "first":
                    return Message("assistant", "received")
                if messages[-1].role == "tool":
                    return Message("assistant", messages[-1].content)
                args = {"path": path}
                if ctx.request_id == "latest":
                    args["version"] = "latest"
                return Message("assistant", "", [ToolCall("r", "read", args)])

        app = AgentRuntimeApp(store=self.store, model=Model())
        ctx = ExecutionContext("trace-first", tid, self.scope, "first", attachment_hashes={path: original.sha256})
        await app.run_turn("请保留文件", ctx=ctx)
        await app.compactor.drain()
        self.store.save_summary_if_current(tid, "用户发送了 note.txt", self.store.list_messages(tid)[-1].msg_id, expected_cursor=0)
        self.store.write_workspace_file(tid, path, "unsent draft", actor_id=self.scope.user_id)
        for request, expected in (("followup", "sent version"), ("latest", "unsent draft")):
            reply = await app.run_turn("读取文件", scope=self.scope, thread_id=tid, request_id=request)
            self.assertIn(expected, reply["final_answer"])
            await app.compactor.drain()

    async def test_draft_removal_preserves_visual_tool_receipt(self):
        tid, path = "pictures", "uploads/image.png"
        self.store.create_thread(self.scope, tid, "pictures")
        rec = self.store.write_workspace_binary(tid, path, b"pic", actor_id=self.scope.user_id,
                                               is_binary=True, extracted_text="[image]", content_type="image/png")
        self.store.record_turn_start(tid, "trace", "请读取工作区图片")
        visual = Message("tool", "read", name="read", tool_call_id="r",
                         metadata={"visuals": [{"path": path, "sha256": rec.sha256}]})
        self.store.save_turn_messages(tid, "trace", [visual], step_key="tool:1:r")
        self.store.delete_workspace_file(tid, path, draft_sha256=rec.sha256)
        self.assertEqual(self.store.read_workspace_bytes(tid, path, sha256=rec.sha256)[0], b"pic")

    async def test_pinned_download_overlapping_duplicate_replacement(self):
        tid, path = "overlap", "uploads/r.txt"
        self.store.create_thread(self.scope, tid, "overlap")
        def write(content):
            return self.store.write_workspace_file(tid, path, content, actor_id=self.scope.user_id)
        pin = write("original").sha256
        self.store.record_turn_start(tid, "trace", "retain", {path: pin})
        write("original")
        located, release = threading.Event(), threading.Event()
        read = self.store.oss.get_bytes
        def delayed_read(key):
            located.set()
            if not release.wait(5):
                raise AssertionError("test reader timed out")
            return read(key)
        with patch.object(self.store.oss, "get_bytes", side_effect=delayed_read):
            reader = asyncio.create_task(asyncio.to_thread(self.store.read_workspace_bytes, tid, path, sha256=pin))
            self.assertTrue(await asyncio.to_thread(located.wait, 3))
            writer = asyncio.create_task(asyncio.to_thread(write, "replacement"))
            try:
                done, _ = await asyncio.wait([writer], timeout=0.2)
                self.assertFalse(done, "overwrite retired the file while its bytes were being read")
            finally:
                release.set()
                data, _ = await asyncio.gather(reader, writer)
            self.assertEqual(data[0], b"original")
        self.assertEqual(self.store.read_workspace_bytes(tid, path, sha256=pin)[0], b"original")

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

    async def test_approval_caller_cancel_or_restart_before_handoff(self):
        from agent_runtime.api.approvals import resume_approval_sse
        from agent_runtime.api.schemas import ApprovalResumeRequest

        writes = []
        @tool(risk_level=RiskLevel.HIGH_RISK)
        def submit(ctx):
            writes.append(ctx.op_key)
            return "receipt"

        class Model:
            async def generate(self, *, messages, **kwargs):
                if messages[-1].role == "tool":
                    return Message("assistant", "done")
                return Message("assistant", "", tool_calls=[ToolCall("one", "submit", {})])

        for mode in ("sdk", "sse", "restart", "boot"):
            app = AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
            paused = await app.run_turn("submit", thread_id=mode, scope=self.scope)
            rid = paused["run_id"]
            review_id = paused["__interrupt__"][0]["review_id"]
            decision = ApprovalDecision(review_id, True, self.scope.user_id, "核对通过")
            original = self.store.begin_approval_resume
            previous = len(writes)
            if mode in ("restart", "boot"):
                original(rid, decision)
                original(rid, decision)
                with self.assertRaises(RunStateError):
                    original(rid, ApprovalDecision(review_id, True, self.scope.user_id, "另一条备注"))
                self.assertEqual(self.store.get_approval_ticket(review_id).reason, decision.reason)
                self.assertEqual(app.run_service.reap_stale_runs(stale_after_sec=0), 0)
                self.assertEqual(self.store.get_run(rid).status, "paused")
                app = AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
                with self.assertRaises(RunStateError):
                    await app.resume_approval(thread_id=mode, scope=self.scope,
                                              decision=ApprovalDecision(review_id, False, self.scope.user_id))
                if mode == "restart":
                    await app.resume_approval(thread_id=mode, scope=self.scope, decision=decision)
                else:
                    other_worker = AgentRuntimeApp(store=self.store, tools=[submit], model=Model())
                    await asyncio.gather(app.recover_approval_handoffs(), other_worker.recover_approval_handoffs())
            else:
                saved, release = threading.Event(), threading.Event()
                def save(*args):
                    original(*args)
                    saved.set()
                    release.wait(5)
                with patch.object(self.store, "begin_approval_resume", side_effect=save):
                    if mode == "sdk":
                        coro = app.resume_approval(thread_id=mode, scope=self.scope, decision=decision)
                    else:
                        req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=app)),
                                              headers={"X-User-Id": self.scope.user_id})
                        coro = resume_approval_sse(review_id, req, ApprovalResumeRequest(approved=True, thread_id=mode))
                    caller = asyncio.create_task(coro)
                    try:
                        self.assertTrue(await asyncio.to_thread(saved.wait, 3))
                        caller.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await caller
                    finally:
                        release.set()
            async def wait_for_completion():
                while self.store.get_run(rid).status in ("paused", "running"):
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait_for_completion(), timeout=5)
            self.assertEqual(self.store.get_run(rid).status, "completed")
            self.assertEqual(len(writes), previous + 1)
            receipt, = [m for m in self.store.list_messages(mode) if m.role == "tool"]
            self.assertEqual((receipt.content, receipt.metadata["op_key"]), ("receipt", writes[-1]))
            await app.compactor.drain()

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
        self.store.acquire_approval_execution(paused["run_id"], decision.review_id)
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
