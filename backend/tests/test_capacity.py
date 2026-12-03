"""Capacity follows the work across HTTP, SDK, cancellation and approval recovery."""
import asyncio
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from agent_runtime import AgentRuntimeApp, ApprovalDecision, CapacityExceeded, Message, RiskLevel, ToolCall, tool
from agent_runtime.api import approvals, chat_stream, threads
from agent_runtime.infra.documents import parse_uploaded_document
from tests._pg_harness import reset_test_db


class TestCapacity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = reset_test_db()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.addCleanup(self.release.set)

        @tool(risk_level=RiskLevel.HIGH_RISK)
        async def confirm():
            return "ok"

        async def generate(*, ctx, messages, **kwargs):
            if ctx.thread_id == "busy" or messages[-1].role == "tool":
                self.entered.set()
                await self.release.wait()
            elif ctx.thread_id.startswith("approve"):
                return Message("assistant", "", [ToolCall("confirm", "confirm", {})])
            return Message("assistant", "done")

        model = SimpleNamespace(generate=generate)
        with patch.dict(os.environ, AGENT_MAX_CONCURRENT_RUNS="1", AGENT_MAX_CONCURRENT_UPLOADS="1"):
            self.runtime = AgentRuntimeApp(store=self.store, model=model, tools=[confirm])
        api = FastAPI()
        api.state.runtime = self.runtime
        for router in (chat_stream.router, approvals.router, threads.router):
            api.include_router(router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    def assert_busy(self, response):
        self.assertEqual(response.status_code, 503, response.text)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    async def test_run_and_resume_share_slots_across_http_and_sdk(self):
        paused = await self.runtime.run_turn("confirm", thread_id="approve")
        review = paused["__interrupt__"][0]["review_id"]
        resume_url = f"/approvals/{review}/resume/sse"
        job = asyncio.create_task(self.client.post("/chat/sse", json={"thread_id": "busy", "message": "hold"}))
        try:
            await asyncio.wait_for(self.entered.wait(), 3)
            with self.assertRaises(CapacityExceeded):
                await self.runtime.run_turn("hold", thread_id="rejected")
            self.assert_busy(await self.client.post("/chat/sse", json={"message": "hold", "thread_id": "rejected"}))
            self.assertEqual(self.store.rows("SELECT 1 FROM agent_threads WHERE thread_id='rejected'"), [])
            self.assert_busy(await self.client.post(resume_url, json={"approved": True}))
            self.assertEqual(self.store.get_approval_ticket(review).decision, "pending")
            run_id = self.store.get_active_run("busy").run_id
            self.assertEqual((await self.client.get("/runs/" + run_id)).json()["status"], "running")
            self.assertEqual((await self.client.post("/chat/abort", json={"run_id": run_id})).status_code, 202)
            self.assertIn("event: cancelled", (await asyncio.wait_for(job, 3)).text)

            self.entered.clear()
            resume = asyncio.create_task(self.client.post(resume_url, json={"approved": True}))
            try:
                await asyncio.wait_for(self.entered.wait(), 3)
                with self.assertRaises(CapacityExceeded):
                    await self.runtime.run_turn("still full")
            finally:
                self.release.set()
                self.assertIn("event: done", (await asyncio.wait_for(resume, 3)).text)
            self.assertEqual((await self.runtime.run_turn("retry", thread_id="rejected"))["status"], "completed")
        finally:
            self.release.set()
            await job

    async def test_recovery_drains_more_tickets_than_slots(self):
        runs = []
        for tid in ("approve-a", "approve-b"):
            paused = await self.runtime.run_turn("confirm", thread_id=tid)
            decision = ApprovalDecision(paused["__interrupt__"][0]["review_id"], True, "default")
            self.store.begin_approval_resume(paused["run_id"], decision)
            runs.append(paused["run_id"])
        await self.runtime.recover_approval_handoffs()
        try:
            await asyncio.wait_for(self.entered.wait(), 3)
            self.assertCountEqual([self.store.get_run(rid).status for rid in runs], ["running", "paused"])
            with self.assertRaises(CapacityExceeded):
                await self.runtime.run_turn("hold")
        finally:
            self.release.set()
            await asyncio.wait_for(asyncio.gather(*self.runtime._approval_owners), 5)
        self.assertEqual([self.store.get_run(rid).status for rid in runs], ["completed", "completed"])

    async def test_busy_upload_is_rejected_before_body_even_after_caller_cancels(self):
        entered, release = threading.Event(), threading.Event()

        def parse(name, raw):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test parser was never released")
            return parse_uploaded_document(name, raw)

        self.runtime.document_parser = parse
        url = "/threads/docs/files"
        (await self.client.post("/threads", json={"thread_id": "docs"})).raise_for_status()
        upload = asyncio.create_task(self.client.post(url, files={"file": ("one.txt", b"one")}))
        async def unread_body():
            self.fail("overloaded upload consumed the multipart body")
            yield b""

        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            upload.cancel()
            self.assert_busy(await self.client.post(url, content=unread_body(),
                             headers={"Content-Type": "multipart/form-data; boundary=test"}))
            self.assertEqual((await self.runtime.run_turn("hello"))["status"], "completed")
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await upload
        (await self.client.post(url, files={"file": ("two.txt", b"two")})).raise_for_status()

    async def test_cancelled_sync_call_keeps_capacity_until_thread_exits(self):
        from agent_runtime.framework.core import config
        entered, release = threading.Event(), threading.Event()
        def blocked():
            entered.set()
            release.wait(5)
        calls = config.SyncToolCalls()
        with patch.object(config, "_sync_slots", threading.BoundedSemaphore(1)):
            task = asyncio.create_task(calls.invoke(blocked))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                with self.assertRaises(CapacityExceeded):
                    await calls.invoke(lambda: None)
                from agent_runtime.framework.core.security.identity import HeaderIdentityResolver
                from agent_runtime.framework.core.security.models import resolve_identity_async
                scope = await resolve_identity_async(HeaderIdentityResolver(), {"X-User-Id": "alice"})
                self.assertEqual(scope.user_id, "alice")
                other = AgentRuntimeApp(store=self.store)
                await asyncio.wait_for(other.shutdown(), .5)
                self.assertTrue(calls.pending)
                (await self.client.get("/threads")).raise_for_status()
                self.store.create_thread(self.runtime.default_identity(), "control", "control")
                ctx, run = await self.runtime.prepare_turn_run("hello", thread_id="control")
                (await self.client.get("/runs/" + run.run_id)).raise_for_status()
                (await self.client.post("/chat/abort", json={"run_id": run.run_id})).raise_for_status()

            finally:
                release.set()
                await calls.drain()
            self.assertEqual(await calls.invoke(lambda: 42), 42)

    async def test_old_run_cannot_write_into_recreated_thread(self):
        scope = self.runtime.default_identity()
        ctx, run = await self.runtime.prepare_turn_run("hello", thread_id="recreated")
        self.store.delete_thread(scope, ctx.thread_id)
        self.store.create_thread(scope, ctx.thread_id, "new")
        with self.assertRaises(LookupError):
            self.store.write_workspace_file(ctx.thread_id, "old.txt", "stale",
                                            actor_id=scope.user_id, run_id=run.run_id)
        self.assertEqual(self.store.list_workspace_files(ctx.thread_id), [])

    async def test_shutdown_waits_for_approval_handoff_before_returning(self):
        entered, release = threading.Event(), threading.Event()
        paused = await self.runtime.run_turn("confirm", thread_id="approve")
        review = paused["__interrupt__"][0]["review_id"]
        original = self.store.begin_approval_resume
        def blocked(*args):
            original(*args)
            entered.set()
            release.wait(5)
        with patch.object(self.store, "begin_approval_resume", side_effect=blocked):
            caller = asyncio.create_task(self.runtime.resume_approval(
                thread_id="approve", decision=ApprovalDecision(review, True, "default")))
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            shutdown = asyncio.create_task(self.runtime.shutdown())
            try:
                await asyncio.sleep(.05)
                self.assertFalse(shutdown.done())
            finally:
                release.set()
                await asyncio.wait_for(shutdown, 3)
                await caller
        self.assertEqual(self.store.get_run(paused["run_id"]).status, "paused")
        self.assertEqual(self.store.get_approval_ticket(review).decision, "approved")


    async def test_file_list_and_snapshot_share_public_fields(self):
        scope = self.runtime.default_identity()
        self.store.create_thread(scope, "files", "files")
        record = self.store.write_workspace_file("files", "report.txt", "hello", actor_id=scope.user_id)
        listed = (await self.client.get("/threads/files/files")).json()["files"]
        snapshot = self.store.get_thread_state_snapshot(scope, "files")
        self.assertEqual(listed, snapshot["workspace_files"])
        self.assertEqual(listed, [record.public()])
        self.assertNotIn("oss_key", listed[0])
        self.assertNotIn("extracted_oss_key", listed[0])

    async def test_shutdown_during_approval_claim_defers_execution(self):
        entered, release = threading.Event(), threading.Event()
        paused = await self.runtime.run_turn("confirm", thread_id="approve")
        review = paused["__interrupt__"][0]["review_id"]
        original = self.store.acquire_approval_execution
        def blocked(*args):
            claim = original(*args)
            entered.set()
            release.wait(5)
            return claim
        with patch.object(self.store, "acquire_approval_execution", side_effect=blocked):
            caller = asyncio.create_task(self.runtime.resume_approval(
                thread_id="approve", decision=ApprovalDecision(review, True, "default")))
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            shutdown = asyncio.create_task(self.runtime.shutdown())
            try:
                await asyncio.sleep(.05)
                self.assertFalse(shutdown.done())
            finally:
                release.set()
                await asyncio.wait_for(shutdown, 3)
                with self.assertRaises(CapacityExceeded):
                    await caller
        self.assertFalse(self.entered.is_set())
        self.assertEqual(self.store.get_run(paused["run_id"]).status, "paused")
        self.assertIsNone(self.store.get_approval_ticket(review).consumed_at)
