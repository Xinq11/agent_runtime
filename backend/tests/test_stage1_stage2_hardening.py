"""Tests for Stage 1 (clarification dispatch, compaction bounds, strict @tool types)
and Stage 2 (file quotas, low-disk guard, TTL lifecycle, active-run protection, retryable GC).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import enum
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Literal, Optional
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from agent_runtime import (
    AgentRuntimeApp,
    ApprovalDecision,
    AuthScope,
    ExecutionContext,
    Message,
    RiskLevel,
    ToolCall,
    tool,
)
from agent_runtime.api import approvals, chat_stream, threads
from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.core.contracts.artifacts import StorageQuotaExceeded
from agent_runtime.framework.tools.gateway import ToolGateway
from agent_runtime.framework.tools.registry import ToolRegistry
from agent_runtime.infra.files import LocalFileStore
from tests._pg_harness import reset_test_db


class _Color(enum.Enum):
    RED = "red"
    GREEN = "green"


class _Priority(enum.Enum):
    LOW = 1
    HIGH = 2


class _CustomObj:
    pass


class TestStage1Unit(unittest.IsolatedAsyncioTestCase):
    async def test_tool_supports_literal_and_enum_and_rejects_unsupported_types(self):
        @tool(risk_level=RiskLevel.READ)
        async def classify(
            color: _Color,
            mode: Literal["fast", "accurate"] = "fast",
            priority: Optional[_Priority] = None,
            tags: list[_Color] = (),
        ) -> str:
            return f"{color.name}:{mode}:{priority.name if priority else 'NONE'}:{[t.name for t in tags]}"

        props = classify.parameters_schema["properties"]
        self.assertEqual(props["color"], {"enum": ["red", "green"], "type": "string"})
        self.assertEqual(props["mode"], {"enum": ["fast", "accurate"], "type": "string", "default": "fast"})
        self.assertEqual(props["priority"], {"enum": [1, 2, None], "type": ["integer", "null"]})
        self.assertEqual(props["tags"]["items"], {"enum": ["red", "green"], "type": "string"})

        registry = ToolRegistry()
        registry.register(classify)
        gw = ToolGateway(store=SimpleNamespace(), registry=registry)
        ctx = ExecutionContext("tr_1", "th_1", AuthScope("u1"), "req_1")

        ok_res = await gw.execute_one(
            ToolCall("c1", "classify", {"color": "red", "mode": "accurate", "priority": 2, "tags": ["green"]}),
            ctx,
        )
        self.assertTrue(ok_res.ok, ok_res.content)
        self.assertEqual(ok_res.content, "RED:accurate:HIGH:['GREEN']")

        bad_enum = await gw.execute_one(
            ToolCall("c2", "classify", {"color": "blue"}),
            ctx,
        )
        self.assertFalse(bad_enum.ok)
        self.assertEqual(bad_enum.error_code, "invalid_args")

        bad_bool_int = await gw.execute_one(
            ToolCall("c3", "classify", {"color": "red", "priority": True}),
            ctx,
        )
        self.assertFalse(bad_bool_int.ok)
        self.assertEqual(bad_bool_int.error_code, "invalid_args")

        with self.assertRaises(TypeError):
            @tool
            def bad_datetime(when: datetime) -> str:
                return str(when)

        with self.assertRaises(TypeError):
            @tool
            def bad_custom(obj: _CustomObj) -> str:
                return str(obj)

    async def test_compactor_bounds_concurrency_and_pending_queue(self):
        started: list[str] = []
        active = 0
        peak_active = 0
        release = asyncio.Event()

        class _SlowStore:
            def get_summary(self, thread_id):
                return "", 0

            def list_context_messages(self, thread_id, cursor):
                return []

        compactor = SessionCompactor(
            _SlowStore(),
            model=None,
            budget=ContextBudget(),
            max_concurrent=1,
            max_pending=2,
        )

        async def fake_after_turn(ctx, fixed_tokens):
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            started.append(ctx.thread_id)
            try:
                await release.wait()
            finally:
                active -= 1

        compactor._after_turn = fake_after_turn

        for i in range(5):
            ctx = ExecutionContext(f"tr_{i}", f"th_{i}", AuthScope("u1"), f"req_{i}")
            compactor.schedule(ctx, 100)
        # Duplicate for queued thread should coalesce without growing queue
        compactor.schedule(ExecutionContext("tr_dup", "th_1", AuthScope("u1"), "req_dup"), 200)

        self.assertEqual(len(compactor.tasks), 1)
        self.assertEqual(len(compactor._pending), 2)
        self.assertEqual(list(compactor._pending.keys()), ["th_1", "th_2"])

        release.set()
        await asyncio.sleep(0.05)
        await compactor.drain()

        self.assertEqual(peak_active, 1)
        self.assertEqual(started, ["th_0", "th_1", "th_2"])
        self.assertEqual(len(compactor.tasks), 0)
        self.assertEqual(len(compactor._pending), 0)

    async def test_local_file_store_disk_low_water_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            fs = LocalFileStore(tmp)
            fake_usage = SimpleNamespace(total=1000, used=950, free=50)
            with patch.dict(os.environ, AGENT_MIN_FREE_DISK_BYTES="100"), patch(
                "agent_runtime.infra.files.shutil.disk_usage", return_value=fake_usage
            ):
                with self.assertRaises(StorageQuotaExceeded) as cm:
                    fs.check_disk_space(10)
                self.assertEqual(cm.exception.code, "disk_low_water")
                self.assertEqual(cm.exception.status_code, 507)


class TestStage1And2Postgres(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = reset_test_db()

    async def test_clarification_pauses_before_write_and_redecides_with_user_answer(self):
        events: list[str] = []

        @tool(risk_level=RiskLevel.READ)
        async def inspect_target() -> str:
            events.append("read")
            return "inspected"

        @tool(risk_level=RiskLevel.WRITE)
        async def mutate_state(note: str) -> str:
            events.append(f"write:{note}")
            return f"mutated:{note}"

        step_calls = 0

        async def generate(*, ctx, messages, **kwargs):
            nonlocal step_calls
            step_calls += 1
            if step_calls == 1:
                return Message(
                    "assistant",
                    "",
                    [
                        ToolCall("c_read", "inspect_target", {}),
                        ToolCall("c_write", "mutate_state", {"note": "A"}),
                        ToolCall("c_ask", "ask_user", {"question": "选 A 还是 B？", "options": ["A", "B"]}),
                    ],
                )
            if step_calls == 2:
                # Verify model sees both the user's answer "B" and the deferred notice for mutate_state
                tool_msgs = {m.name: m.content for m in messages if m.role == "tool"}
                self.assertIn('"answer": "B"', tool_msgs.get("ask_user", ""))
                self.assertIn("deferred_until_clarification", tool_msgs.get("mutate_state", ""))
                return Message(
                    "assistant",
                    "",
                    [ToolCall("c_write_b", "mutate_state", {"note": "B"})],
                )
            return Message("assistant", "已按您的回答 B 完成写入")

        runtime = AgentRuntimeApp(
            store=self.store,
            model=SimpleNamespace(generate=generate),
            tools=[inspect_target, mutate_state],
        )
        scope = AuthScope("u_clarify")
        self.store.create_thread(scope, "th_clarify", "clarify")

        out = await runtime.run_turn("执行", thread_id="th_clarify", scope=scope)
        self.assertEqual(out["status"], "paused")
        ticket = out["__interrupt__"][0]
        self.assertEqual(ticket["summary"]["kind"], "clarification")
        # Crucial invariant: read ran, write("A") did NOT run before clarification pause
        self.assertEqual(events, ["read"])

        resumed = await runtime.resume_approval(
            thread_id="th_clarify",
            decision=ApprovalDecision(ticket["review_id"], True, scope.user_id, "B"),
            scope=scope,
        )
        self.assertEqual(resumed["status"], "completed")
        # Crucial P1-1 invariant: stale write("A") NEVER executed; model re-decided and wrote "B"
        self.assertEqual(events, ["read", "write:B"])

    async def test_approval_api_accepts_answer_for_clarification_and_requires_approved_for_high_risk(self):
        @tool(risk_level=RiskLevel.HIGH_RISK)
        async def dangerous_op() -> str:
            return "executed"

        async def generate(*, ctx, messages, **kwargs):
            if messages[-1].role == "tool":
                return Message("assistant", "done")
            if ctx.thread_id == "th_ask":
                return Message("assistant", "", [ToolCall("c1", "ask_user", {"question": "选哪个？"})])
            return Message("assistant", "", [ToolCall("c2", "dangerous_op", {})])

        runtime = AgentRuntimeApp(
            store=self.store,
            model=SimpleNamespace(generate=generate),
            tools=[dangerous_op],
        )
        api = FastAPI()
        api.state.runtime = runtime
        api.include_router(approvals.router)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test")
        self.addAsyncCleanup(client.aclose)

        scope = AuthScope("default")
        self.store.create_thread(scope, "th_ask", "ask")
        self.store.create_thread(scope, "th_hr", "hr")

        ask_out = await runtime.run_turn("hi", thread_id="th_ask", scope=scope)
        ask_review = ask_out["__interrupt__"][0]["review_id"]
        # Clarification accepts {answer: "..."} without approved
        resp = await client.post(f"/approvals/{ask_review}/resume/sse", json={"answer": "选 A"})
        self.assertEqual(resp.status_code, 200, resp.text)

        hr_out = await runtime.run_turn("hi", thread_id="th_hr", scope=scope)
        hr_ticket = hr_out["__interrupt__"][0]
        self.assertEqual(hr_ticket["summary"]["kind"], "approval")
        # Standard high-risk approval rejects missing `approved`
        bad_resp = await client.post(f"/approvals/{hr_ticket['review_id']}/resume/sse", json={"reason": "ok"})
        self.assertEqual(bad_resp.status_code, 422)

    async def test_workspace_quotas_ttl_active_run_protection_and_retryable_gc(self):
        scope = AuthScope("u_quota")
        self.store.create_thread(scope, "th_q1", "q1")
        self.store.create_thread(AuthScope("u_other"), "th_q2", "q2")

        # 1. Per-user quota enforcement
        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES="20", AGENT_MAX_TOTAL_STORAGE_BYTES="100"):
            rec = self.store.write_workspace_file("th_q1", "a.txt", "1234567890", actor_id=scope.user_id)
            self.assertEqual(rec.size_bytes, 10)
            with self.assertRaises(StorageQuotaExceeded) as cm:
                self.store.write_workspace_file("th_q1", "b.txt", "123456789012345", actor_id=scope.user_id)
            self.assertEqual(cm.exception.code, "quota_exceeded")

        # 2. Global quota enforcement
        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES="100", AGENT_MAX_TOTAL_STORAGE_BYTES="15"):
            with self.assertRaises(StorageQuotaExceeded) as cm:
                self.store.write_workspace_file("th_q2", "c.txt", "1234567890", actor_id="u_other")
            self.assertEqual(cm.exception.code, "quota_exceeded")

        # 3. Expire a.txt in DB and verify active-run protection vs idle expiry
        with self.store.transaction() as cur:
            cur.execute(
                "UPDATE workspace_files SET expires_at = now() - interval '5 minutes' WHERE thread_id='th_q1' AND logical_path='a.txt'"
            )
            cur.execute(
                """INSERT INTO agent_runs(run_id, thread_id, actor_id, trace_id, request_id, status)
                   VALUES ('run_active', 'th_q1', %s, 'tr_a', 'req_a', 'paused')""",
                (scope.user_id,),
            )

        # While paused run exists: readable & protected from GC
        text, meta, err = self.store.read_workspace_file("th_q1", "a.txt")
        self.assertIsNone(err)
        self.assertEqual(text, "1234567890")
        self.assertFalse(meta.expired)
        self.assertEqual(self.store.reap_expired_workspace_files(limit=10), 0)

        # Mark run completed -> file now reports file_expired on read & expired=True in listing
        with self.store.transaction() as cur:
            cur.execute("UPDATE agent_runs SET status='completed' WHERE run_id='run_active'")

        text2, meta2, err2 = self.store.read_workspace_file("th_q1", "a.txt")
        self.assertIsNone(text2)
        self.assertEqual(err2, "file_expired")
        self.assertTrue(meta2.expired)
        listed = self.store.list_workspace_files("th_q1")
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].expired)

        # 4. Unified retryable GC: first sweep removes business row & persists pending_blob_deletions on OSError
        blob_path = self.store.oss._path(rec.oss_key)
        self.assertTrue(blob_path.exists())
        with patch.object(self.store.oss, "delete_object", side_effect=OSError("disk busy")):
            reaped_first = self.store.reap_expired_workspace_files(limit=10)
        self.assertEqual(reaped_first, 1)
        self.assertTrue(blob_path.exists())
        self.assertEqual(self.store.list_workspace_files("th_q1"), [])
        self.assertEqual(
            [r["oss_key"] for r in self.store.rows("SELECT oss_key FROM pending_blob_deletions")],
            [rec.oss_key],
        )

        # Advance backoff -> retry sweep deletes the blob from disk and clears pending_blob_deletions
        with self.store.transaction() as cur:
            cur.execute("UPDATE pending_blob_deletions SET next_retry_at = now() - interval '1 second'")
        reaped_second = self.store.reap_pending_blob_deletions(limit=10)
        self.assertEqual(reaped_second, 1)
        self.assertFalse(blob_path.exists())
        self.assertEqual(self.store.rows("SELECT 1 FROM pending_blob_deletions"), [])
        self.assertEqual(self.store.rows("SELECT 1 FROM workspace_files WHERE thread_id='th_q1'"), [])

    async def test_reclaim_expired_outputs_and_traces(self):
        scope = AuthScope("u_gc")
        self.store.create_thread(scope, "th_gc", "gc")
        with self.store.transaction() as cur:
            cur.execute(
                "INSERT INTO runtime_traces(trace_id, thread_id, created_at) VALUES ('tr_old', 'th_gc', now() - interval '45 days')"
            )
            cur.execute(
                """INSERT INTO agent_spans(trace_id, span_id, service_name, operation_name, start_ms, duration_ms)
                   VALUES ('tr_old', 'sp_old', 'agent-runtime', 'chat', 1, 10)"""
            )
        ctx = ExecutionContext("tr_old", "th_gc", scope, "req_gc")
        blob = self.store.save_tool_output(ctx, "search", "payload" * 20, "preview", ttl_sec=1)
        with self.store.transaction() as cur:
            cur.execute("UPDATE tool_outputs SET expires_at = now() - interval '1 minute' WHERE ref_id=%s", (blob.ref_id,))

        out_path = self.store.oss._path(blob.oss_key)
        self.assertTrue(out_path.exists())

        counts = self.store.reclaim_expired_data(batch_size=50, trace_ttl_days=30)
        self.assertEqual(counts["tool_outputs"], 1)
        self.assertEqual(counts["traces"], 1)
        self.assertFalse(out_path.exists())
        self.assertEqual(self.store.rows("SELECT 1 FROM agent_spans WHERE trace_id='tr_old'"), [])

    async def test_p1_2_concurrent_cross_thread_quota_cannot_bypass_limit(self):
        scope = AuthScope("u_conc")
        self.store.create_thread(scope, "th_c1", "c1")
        self.store.create_thread(scope, "th_c2", "c2")
        barrier = threading.Barrier(2)

        def write_one(tid: str) -> str:
            barrier.wait(timeout=5)
            try:
                self.store.write_workspace_file(tid, "f.txt", "123456", actor_id=scope.user_id)
                return "ok"
            except StorageQuotaExceeded:
                return "quota_exceeded"

        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES="10", AGENT_MAX_TOTAL_STORAGE_BYTES="100"):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = sorted(pool.map(write_one, ["th_c1", "th_c2"]))

        self.assertEqual(results, ["ok", "quota_exceeded"])
        total = self.store.rows("SELECT COALESCE(SUM(size_bytes), 0) AS s FROM workspace_files WHERE updated_by=%s", (scope.user_id,))
        self.assertEqual(int(total[0]["s"]), 6)

    async def test_p1_3_delete_thread_persists_pending_blobs_on_unlink_failure(self):
        scope = AuthScope("u_del")
        self.store.create_thread(scope, "th_del", "del")
        rec1 = self.store.write_workspace_file("th_del", "a.txt", "hello", actor_id=scope.user_id)
        rec2 = self.store.write_workspace_file("th_del", "a.txt", "world", actor_id=scope.user_id)
        p1 = self.store.oss._path(rec1.oss_key)
        p2 = self.store.oss._path(rec2.oss_key)
        self.assertTrue(p1.exists() and p2.exists())

        with patch.object(self.store.oss, "delete_object", side_effect=OSError("disk locked")):
            deleted = self.store.delete_thread(scope, "th_del")
        self.assertTrue(deleted)
        # DB metadata is gone, blobs are still on disk, and durable pending_blob_deletions captured both
        self.assertTrue(p1.exists() and p2.exists())
        pending = self.store.rows("SELECT oss_key FROM pending_blob_deletions")
        self.assertEqual({r["oss_key"] for r in pending}, {rec1.oss_key, rec2.oss_key})

        # Advance retry backoff and verify next GC sweep retries and deletes both blobs cleanly
        with self.store.transaction() as cur:
            cur.execute("UPDATE pending_blob_deletions SET next_retry_at = now() - interval '1 second'")
        counts = self.store.reclaim_expired_data(batch_size=50)
        self.assertEqual(counts["pending_blobs"], 2)
        self.assertFalse(p1.exists())
        self.assertFalse(p2.exists())
        self.assertEqual(self.store.rows("SELECT 1 FROM pending_blob_deletions"), [])

    async def test_p2_4_historical_upload_version_expires_independently(self):
        scope = AuthScope("u_hist")
        self.store.create_thread(scope, "th_hist", "hist")
        v1 = self.store.write_workspace_file("th_hist", "r.txt", "v1_content", actor_id=scope.user_id, ttl_sec=1)
        v2 = self.store.write_workspace_file("th_hist", "r.txt", "v2_content", actor_id=scope.user_id, ttl_sec=0)
        p1 = self.store.oss._path(v1.oss_key)
        p2 = self.store.oss._path(v2.oss_key)
        self.assertTrue(p1.exists() and p2.exists())

        with self.store.transaction() as cur:
            cur.execute(
                "UPDATE workspace_upload_versions SET expires_at = now() - interval '1 day' WHERE thread_id='th_hist' AND sha256=%s",
                (v1.sha256,),
            )

        counts = self.store.reclaim_expired_data(batch_size=50)
        self.assertEqual(counts["upload_versions"], 1)
        self.assertEqual(counts["workspace_files"], 0)
        self.assertFalse(p1.exists())
        self.assertTrue(p2.exists())
        text, _, err = self.store.read_workspace_file("th_hist", "r.txt")
        self.assertIsNone(err)
        self.assertEqual(text, "v2_content")

    async def test_p2_5_overwrite_quota_does_not_double_count_archived_version(self):
        scope = AuthScope("u_ovw")
        self.store.create_thread(scope, "th_ovw", "ovw")
        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES="10", AGENT_MAX_TOTAL_STORAGE_BYTES="100"):
            self.store.write_workspace_file("th_ovw", "f.txt", "aaaa", actor_id=scope.user_id)
            # Overwrite with different 4 bytes -> physical usage is 4 (archived) + 4 (current) = 8 <= 10
            rec2 = self.store.write_workspace_file("th_ovw", "f.txt", "bbbb", actor_id=scope.user_id)
            self.assertEqual(rec2.version, 2)
            # Adding another 4 bytes -> 12 > 10 must fail
            with self.assertRaises(StorageQuotaExceeded):
                self.store.write_workspace_file("th_ovw", "f.txt", "cccc", actor_id=scope.user_id)

    async def test_r2_1_historical_version_download_protected_by_for_share_against_gc(self):
        scope = AuthScope("u_lock")
        self.store.create_thread(scope, "th_lock", "lock")
        old = self.store.write_workspace_file("th_lock", "doc.txt", "old_bytes", actor_id=scope.user_id, ttl_sec=1)
        new = self.store.write_workspace_file("th_lock", "doc.txt", "new_bytes", actor_id=scope.user_id, ttl_sec=0)
        self.assertNotEqual(old.sha256, new.sha256)

        real_get_bytes = self.store.oss.get_bytes
        gc_during_read = []

        def intercepted_get_bytes(key: str) -> bytes:
            # Wait for natural TTL expiration while reader holds FOR SHARE on workspace_upload_versions,
            # then invoke concurrent GC.
            time.sleep(1.15)
            gc_during_read.append(self.store.reap_expired_upload_versions(limit=10))
            return real_get_bytes(key)

        with patch.object(self.store.oss, "get_bytes", side_effect=intercepted_get_bytes):
            raw, rec, err = self.store.read_workspace_bytes("th_lock", "doc.txt", sha256=old.sha256)

        self.assertIsNone(err)
        self.assertEqual(raw, b"old_bytes")
        self.assertEqual(rec.sha256, old.sha256)
        # GC MUST have skipped the locked historical row while the download was in flight
        self.assertEqual(gc_during_read, [0])

        # Once the download transaction commits and releases FOR SHARE, GC reaps it cleanly
        self.assertEqual(self.store.reap_expired_upload_versions(limit=10), 1)
        self.assertFalse(self.store.oss._path(old.oss_key).exists())
        self.assertTrue(self.store.oss._path(new.oss_key).exists())

    async def test_r2_2_failed_pending_blob_does_not_starve_healthy_deletions(self):
        bad_key = "workspaces/th_starve/blobs/bad.bin"
        good_key = "workspaces/th_starve/blobs/good.bin"
        self.store.oss.put_bytes(bad_key, b"bad")
        self.store.oss.put_bytes(good_key, b"good")
        with self.store.transaction() as cur:
            cur.execute(
                "INSERT INTO pending_blob_deletions(oss_key, created_at, next_retry_at) "
                "VALUES (%s, now() - interval '1 day', now() - interval '1 day'), (%s, now(), now())",
                (bad_key, good_key),
            )

        real_delete = self.store.oss.delete_object

        def flaky_delete(key: str) -> None:
            if key == bad_key:
                raise OSError("permanent disk error")
            real_delete(key)

        with patch.object(self.store.oss, "delete_object", side_effect=flaky_delete):
            r1 = self.store.reap_pending_blob_deletions(limit=1)
            r2 = self.store.reap_pending_blob_deletions(limit=1)

        self.assertEqual(r1, 0)
        self.assertEqual(r2, 1)
        self.assertFalse(self.store.oss._path(good_key).exists())
        self.assertTrue(self.store.oss._path(bad_key).exists())
        # Cleanup bad_key
        real_delete(bad_key)

        # Also verify workspace_files GC does not starve when oldest file fails unlink
        scope = AuthScope("u_starve")
        self.store.create_thread(scope, "th_wf_starve", "starve")
        f_bad = self.store.write_workspace_file("th_wf_starve", "bad.txt", "b", actor_id=scope.user_id, ttl_sec=1)
        f_good = self.store.write_workspace_file("th_wf_starve", "good.txt", "g", actor_id=scope.user_id, ttl_sec=1)
        with self.store.transaction() as cur:
            cur.execute(
                "UPDATE workspace_files SET expires_at = now() - interval '2 days' WHERE thread_id='th_wf_starve' AND logical_path='bad.txt'"
            )
            cur.execute(
                "UPDATE workspace_files SET expires_at = now() - interval '1 day' WHERE thread_id='th_wf_starve' AND logical_path='good.txt'"
            )

        def flaky_wf_delete(key: str) -> None:
            if key == f_bad.oss_key:
                raise OSError("permanent disk error")
            real_delete(key)

        with patch.object(self.store.oss, "delete_object", side_effect=flaky_wf_delete):
            w1 = self.store.reap_expired_workspace_files(limit=1)
            w2 = self.store.reap_expired_workspace_files(limit=1)

        self.assertEqual(w1, 1)
        self.assertEqual(w2, 1)
        self.assertFalse(self.store.oss._path(f_good.oss_key).exists())
        self.assertTrue(self.store.oss._path(f_bad.oss_key).exists())
        self.assertEqual(
            [r["oss_key"] for r in self.store.rows("SELECT oss_key FROM pending_blob_deletions WHERE oss_key=%s", (f_bad.oss_key,))],
            [f_bad.oss_key],
        )
        real_delete(f_bad.oss_key)

    async def test_unified_queue_same_path_reupload_and_restart_recovery(self):
        scope = AuthScope("u_reup")
        self.store.create_thread(scope, "th_reup", "reup")
        old = self.store.write_workspace_file("th_reup", "doc.txt", "old_body", actor_id=scope.user_id)
        old_path = self.store.oss._path(old.oss_key)
        self.assertTrue(old_path.exists())

        # Delete file while disk unlink fails (simulates post-commit crash / transient I/O error)
        with patch.object(self.store.oss, "delete_object", side_effect=OSError("io fail")):
            self.store.delete_workspace_file("th_reup", "doc.txt")
        self.assertTrue(old_path.exists())
        self.assertEqual(self.store.list_workspace_files("th_reup"), [])

        # Immediately re-upload at the exact same logical_path -> gets a distinct oss_key
        new = self.store.write_workspace_file("th_reup", "doc.txt", "new_body", actor_id=scope.user_id)
        new_path = self.store.oss._path(new.oss_key)
        self.assertNotEqual(old.oss_key, new.oss_key)
        self.assertTrue(new_path.exists())

        # Advance backoff and run GC twice (idempotent) -> old blob deleted, new file intact
        with self.store.transaction() as cur:
            cur.execute("UPDATE pending_blob_deletions SET next_retry_at = now() - interval '1 second'")
        c1 = self.store.reclaim_expired_data(batch_size=50)
        c2 = self.store.reclaim_expired_data(batch_size=50)
        self.assertEqual(c1["pending_blobs"], 1)
        self.assertEqual(c2["pending_blobs"], 0)
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.exists())
        text, _, err = self.store.read_workspace_file("th_reup", "doc.txt")
        self.assertIsNone(err)
        self.assertEqual(text, "new_body")

    async def test_r3_1_tool_output_read_protected_by_for_share_against_gc(self):
        scope = AuthScope("u_out_lock")
        self.store.create_thread(scope, "th_out_lock", "out_lock")
        self.store.record_turn_start("th_out_lock", "tr_out_lock", "go")
        ctx = ExecutionContext("tr_out_lock", "th_out_lock", scope, "req_out_lock")
        blob = self.store.save_tool_output(ctx, "search", "important tool output payload", "important", ttl_sec=1)

        real_get_text = self.store.oss.get_text
        gc_during_read = []

        def intercepted_get_text(key: str) -> str:
            time.sleep(1.15)
            gc_during_read.append(self.store.reap_expired_outputs(limit=10))
            return real_get_text(key)

        with patch.object(self.store.oss, "get_text", side_effect=intercepted_get_text):
            page, err = self.store.read_tool_output_page(ctx, blob.ref_id, offset=0, limit=100)

        self.assertIsNone(err)
        self.assertIn("important tool output payload", page)
        # GC MUST have skipped the locked tool_outputs row while read_tool_output_page was in flight
        self.assertEqual(gc_during_read, [0])

        # Once the read transaction releases FOR SHARE, GC reaps it cleanly
        self.assertEqual(self.store.reap_expired_outputs(limit=10), 1)
        self.assertFalse(self.store.oss._path(blob.oss_key).exists())

    async def test_r3_2_failed_write_rollback_persists_pending_blob_and_recovers(self):
        scope = AuthScope("u_rb")
        self.store.create_thread(scope, "th_rb", "rb")

        # expected_thread_created_at mismatch fails inside the DB tx AFTER oss.put_bytes has written the blob
        with patch.object(self.store.oss, "delete_object", side_effect=OSError("unlink failed")):
            with self.assertRaises(LookupError):
                self.store.write_workspace_binary(
                    "th_rb",
                    "fail.txt",
                    b"uncommitted_payload",
                    extracted_text="uncommitted_payload",
                    is_binary=False,
                    actor_id=scope.user_id,
                    expected_thread_created_at=datetime(2000, 1, 1),
                )

        pending = self.store.rows("SELECT oss_key FROM pending_blob_deletions")
        self.assertEqual(len(pending), 1)
        orphan_key = pending[0]["oss_key"]
        orphan_path = self.store.oss._path(orphan_key)
        self.assertTrue(orphan_path.exists())

        with self.store.transaction() as cur:
            cur.execute("UPDATE pending_blob_deletions SET next_retry_at = now() - interval '1 second'")
        reaped = self.store.reap_pending_blob_deletions(limit=10)
        self.assertEqual(reaped, 1)
        self.assertFalse(orphan_path.exists())
        self.assertEqual(self.store.rows("SELECT 1 FROM pending_blob_deletions"), [])

        # Also verify DB-unavailable local spool fallback:
        # (a) DB enqueue failure retains spool entry for retry (never lost on failed import)
        fallback_key = "workspaces/th_rb/blobs/local_spool_orphan.bin"
        self.store.oss.put_bytes(fallback_key, b"orphan")
        self.store.oss.record_orphan_blob(fallback_key)
        with patch.object(self.store, "_enqueue_pending_blobs", side_effect=RuntimeError("db down")):
            self.assertEqual(self.store.reap_pending_blob_deletions(limit=10), 0)
        self.assertEqual([k for _, k in self.store.oss.claim_orphan_blobs(limit=10)], [fallback_key])
        self.assertTrue(self.store.oss._path(fallback_key).exists())

        # (b) Concurrent append during an in-flight claim/ack batch is isolated and never lost
        claimed = self.store.oss.claim_orphan_blobs(limit=10)
        concurrent_key = "workspaces/th_rb/blobs/local_spool_concurrent.bin"
        self.store.oss.put_bytes(concurrent_key, b"concurrent")
        self.store.oss.record_orphan_blob(concurrent_key)
        # Ack only the first batch after simulated DB commit -> concurrent entry stays intact
        with self.store.transaction() as cur:
            self.store._enqueue_pending_blobs(cur, [k for _, k in claimed])
        self.store.oss.ack_orphan_blobs([tok for tok, _ in claimed])
        self.assertEqual([k for _, k in self.store.oss.claim_orphan_blobs(limit=10)], [concurrent_key])

        # Next GC pass imports concurrent_key and deletes both blobs cleanly
        self.assertEqual(self.store.reap_pending_blob_deletions(limit=10), 2)
        self.assertFalse(self.store.oss._path(fallback_key).exists())
        self.assertFalse(self.store.oss._path(concurrent_key).exists())
        self.assertEqual(self.store.oss.claim_orphan_blobs(limit=10), [])


if __name__ == "__main__":
    unittest.main()
