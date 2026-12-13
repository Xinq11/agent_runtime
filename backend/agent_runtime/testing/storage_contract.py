"""Reusable unittest contract suites for `StorageProtocol` and `ObjectStoreProtocol`.

Usage (customer repository):

    import unittest
    from agent_runtime.testing import StorageContractTestMixin

    class TestMyCustomStore(StorageContractTestMixin, unittest.TestCase):
        def make_store(self):
            return MyCustomStore(...)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import inspect
import threading
import time
from typing import Any, Type

from agent_runtime.framework.core.contracts import (
    ApprovalDecision,
    AuthScope,
    ExecutionContext,
    Message,
    RunRecord,
    SpanRecord,
)
from agent_runtime.framework.core.contracts.artifacts import WorkspaceVersionConflict
from agent_runtime.framework.core.runs import RunStateError
from agent_runtime.framework.core.storage import (
    ObjectStoreProtocol,
    StorageProtocol,
)


def assert_protocol_signatures(impl_obj: Any, protocol_cls: Type[Any]) -> None:
    """Verify every public method declared on `protocol_cls` is callable on `impl_obj` with compatible
    parameter names, passing kinds (positional vs keyword), defaults, and no extra required parameters.
    """
    proto_methods = {
        name: fn
        for cls in protocol_cls.__mro__
        if getattr(cls, "_is_protocol", False)
        for name, fn in cls.__dict__.items()
        if not name.startswith("_") and callable(fn)
    }
    errors = []
    for name, proto_fn in sorted(proto_methods.items()):
        impl_fn = getattr(impl_obj, name, None)
        if not callable(impl_fn):
            errors.append(f"missing method '{name}'")
            continue
        proto_sig = inspect.signature(proto_fn)
        impl_sig = inspect.signature(impl_fn)
        proto_params = [p for k, p in proto_sig.parameters.items() if k != "self"]
        impl_params = list(impl_sig.parameters.values())
        proto_by_name = {p.name: p for p in proto_params}
        impl_by_name = {p.name: p for p in impl_params}
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in impl_params)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in impl_params)
        impl_pos_params = [
            p for p in impl_params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]

        # 1. Implementation must not add extra required parameters absent from the protocol.
        for ip in impl_params:
            if ip.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if ip.default is inspect.Parameter.empty and ip.name not in proto_by_name:
                errors.append(f"{name}: unexpected required parameter '{ip.name}'")

        # 2. Every protocol parameter must be accepted with compatible passing kind and optionality.
        pos_index = 0
        for p in proto_params:
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
                if not has_var_pos:
                    if pos_index >= len(impl_pos_params):
                        errors.append(f"{name}: positional parameter '{p.name}' cannot be passed positionally")
                    elif p.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD and impl_pos_params[pos_index].name != p.name and not has_var_kw:
                        errors.append(
                            f"{name}: positional parameter #{pos_index} '{impl_pos_params[pos_index].name}' "
                            f"does not match protocol name '{p.name}'"
                        )
                pos_index += 1
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                matched = impl_by_name.get(p.name)
                if matched is None:
                    if not has_var_kw:
                        errors.append(f"{name}: missing keyword-accessible parameter '{p.name}'")
                else:
                    if matched.kind == inspect.Parameter.POSITIONAL_ONLY:
                        errors.append(f"{name}: parameter '{p.name}' must be passable by keyword")
                    if p.default is not inspect.Parameter.empty and matched.default is inspect.Parameter.empty:
                        errors.append(f"{name}: parameter '{p.name}' must be optional")
            elif p.kind == inspect.Parameter.POSITIONAL_ONLY and pos_index - 1 < len(impl_pos_params):
                pos_param = impl_pos_params[pos_index - 1]
                if p.default is not inspect.Parameter.empty and pos_param.default is inspect.Parameter.empty:
                    errors.append(f"{name}: positional parameter '{p.name}' must be optional")
    if errors:
        raise AssertionError(
            f"{type(impl_obj).__name__} does not satisfy {protocol_cls.__name__} signatures:\n  - "
            + "\n  - ".join(errors)
        )


class ObjectStoreContractTestMixin:
    """Contract suite for any `ObjectStoreProtocol` (local disk, S3, OSS, MinIO)."""

    def make_object_store(self) -> ObjectStoreProtocol:
        raise NotImplementedError

    def test_contract_object_store_protocol_and_roundtrip(self):
        oss = self.make_object_store()
        self.assertIsInstance(oss, ObjectStoreProtocol)
        assert_protocol_signatures(oss, ObjectStoreProtocol)
        oss.check_available()
        oss.check_disk_space(16)

        oss.put_bytes("contract/a.bin", b"\x00\x01hello")
        self.assertEqual(oss.get_bytes("contract/a.bin"), b"\x00\x01hello")

        oss.put_text("contract/b.txt", "你好，世界")
        self.assertEqual(oss.get_text("contract/b.txt"), "你好，世界")

        # delete_object must be idempotent
        oss.delete_object("contract/a.bin")
        oss.delete_object("contract/a.bin")
        oss.delete_object("contract/nonexistent.bin")


class StorageContractTestMixin:
    """Contract suite verifying core transaction, idempotency, and concurrency invariants of `StorageProtocol`."""

    def make_store(self) -> StorageProtocol:
        raise NotImplementedError

    def test_contract_protocol_conformance_and_health(self):
        store = self.make_store()
        self.assertIsInstance(store, StorageProtocol)
        assert_protocol_signatures(store, StorageProtocol)
        store.check_health()

    def test_contract_thread_ownership_isolation_and_delete(self):
        store = self.make_store()
        alice = AuthScope("contract_alice")
        bob = AuthScope("contract_bob")

        created = store.create_thread(alice, "ct_th_1", "Alice Thread")
        self.assertEqual(created["thread_id"], "ct_th_1")
        # Idempotent create for same owner
        store.create_thread(alice, "ct_th_1", "Alice Thread")

        # Cross-owner access must raise LookupError
        with self.assertRaises(LookupError):
            store.own_thread(bob, "ct_th_1")
        with self.assertRaises(LookupError):
            store.create_thread(bob, "ct_th_1", "Hijack")

        # Non-empty threads appear in list_threads only for their owner
        store.record_turn_start("ct_th_1", "ct_tr_own", "hi")
        self.assertEqual([t["thread_id"] for t in store.list_threads(alice)], ["ct_th_1"])
        self.assertEqual(store.list_threads(bob), [])

        self.assertTrue(store.delete_thread(alice, "ct_th_1"))
        self.assertFalse(store.delete_thread(alice, "ct_th_1"))

    def test_contract_messages_idempotency_and_summary_cas(self):
        store = self.make_store()
        scope = AuthScope("contract_msg_user")
        store.create_thread(scope, "ct_th_msg", "Msg Thread")

        self.assertFalse(store.has_user_message("ct_th_msg", "ct_tr_1"))
        store.record_turn_start("ct_th_msg", "ct_tr_1", "hello", model_text="")
        self.assertTrue(store.has_user_message("ct_th_msg", "ct_tr_1"))
        self.assertEqual(store.list_messages("ct_th_msg")[0].content, "hello")
        self.assertEqual(store.list_context_messages("ct_th_msg")[0].content, "")
        reply = Message("assistant", "world")
        store.save_turn_messages("ct_th_msg", "ct_tr_1", [reply], step_key="model:1")
        # Duplicate step_key must be idempotent
        store.save_turn_messages("ct_th_msg", "ct_tr_1", [reply], step_key="model:1")

        msgs = store.list_messages("ct_th_msg")
        self.assertEqual(len(msgs), 2)
        self.assertEqual([m.role for m in msgs], ["user", "assistant"])
        self.assertEqual(len(store.list_turn_messages("ct_th_msg", "ct_tr_1")), 2)

        # Summary CAS
        self.assertEqual(store.get_summary("ct_th_msg"), ("", 0))
        self.assertTrue(store.save_summary_if_current("ct_th_msg", "sum1", msgs[-1].msg_id, expected_cursor=0))
        # Stale expected_cursor must fail without overwriting
        self.assertFalse(store.save_summary_if_current("ct_th_msg", "stale", msgs[-1].msg_id, expected_cursor=0))
        self.assertEqual(store.get_summary("ct_th_msg")[0], "sum1")

        # Span persistence
        store.save_span(SpanRecord("ct_tr_1", "sp_1", None, "agent-runtime", "chat", 100, 25, "ok"))
        spans = store.list_spans("ct_tr_1")
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].span_id, "sp_1")

    def test_contract_run_single_active_constraint_and_transitions(self):
        store = self.make_store()
        scope = AuthScope("contract_run_user")
        store.create_thread(scope, "ct_th_run", "Run Thread")

        r1 = RunRecord("ct_run_1", "ct_th_run", scope.user_id, "ct_tr_r1", "ct_req_1", status="running")
        ok1, err1 = store.create_run(r1, scope=scope)
        self.assertTrue(ok1)
        self.assertIsNone(err1)
        self.assertEqual(store.find_request_run_id(scope.user_id, "ct_th_run", "ct_req_1"), "ct_run_1")

        # Second concurrent active run on same thread must be rejected
        r2 = RunRecord("ct_run_2", "ct_th_run", scope.user_id, "ct_tr_r2", "ct_req_2", status="running")
        ok2, err2 = store.create_run(r2, scope=scope)
        self.assertFalse(ok2)
        self.assertTrue(bool(err2))

        # CAS status transition
        self.assertIsNone(store.transition_run_status("ct_run_1", expected=("paused",), new_status="completed"))
        done = store.transition_run_status("ct_run_1", expected=("running",), new_status="completed")
        self.assertIsNotNone(done)
        self.assertEqual(done.status, "completed")
        self.assertIsNone(store.get_active_run("ct_th_run"))

    def test_contract_approval_single_execution_and_consumption(self):
        store = self.make_store()
        scope = AuthScope("contract_appr_user")
        store.create_thread(scope, "ct_th_appr", "Appr Thread")
        r1 = RunRecord("ct_run_appr", "ct_th_appr", scope.user_id, "ct_tr_a1", "ct_req_a1", status="running")
        ok, _ = store.create_run(r1, scope=scope)
        self.assertTrue(ok)
        ctx = ExecutionContext("ct_tr_a1", "ct_th_appr", scope, "ct_req_a1", run_id="ct_run_appr")

        t1 = store.get_or_create_approval(ctx, "op_1", "dangerous", "hash_1", {"kind": "approval"})
        t2 = store.get_or_create_approval(ctx, "op_1", "dangerous", "hash_1", {"kind": "approval"})
        self.assertEqual(t1.review_id, t2.review_id)
        self.assertEqual(store.get_approval_ticket(t1.review_id).review_id, t1.review_id)

        store.transition_run_status("ct_run_appr", expected=("running",), new_status="paused", review_id=t1.review_id)
        store.begin_approval_resume("ct_run_appr", ApprovalDecision(t1.review_id, True, scope.user_id, "ok"))

        # Exactly one worker may acquire execution
        claim = store.acquire_approval_execution("ct_run_appr", t1.review_id)
        self.assertEqual(claim[1], "ct_tr_a1")
        with self.assertRaises(RunStateError):
            store.acquire_approval_execution("ct_run_appr", t1.review_id)

        # Approval ticket may only be consumed once
        loaded = store.get_approval_ticket(t1.review_id)
        self.assertIsNone(store.consume_approval(loaded, ctx))
        self.assertIsNotNone(store.consume_approval(loaded, ctx))

        finished = store.finish_approval_resume("ct_run_appr", t1.review_id, "completed", None)
        self.assertIsNotNone(finished)
        self.assertEqual(finished.status, "completed")

    def test_contract_workspace_files_and_tool_outputs(self):
        store = self.make_store()
        scope = AuthScope("contract_art_user")
        other = AuthScope("contract_art_other")
        store.create_thread(scope, "ct_th_art", "Art Thread")
        store.record_turn_start("ct_th_art", "ct_tr_art", "art")

        rec1 = store.write_workspace_file("ct_th_art", "report.md", "v1 body", actor_id=scope.user_id)
        rec2 = store.write_workspace_file("ct_th_art", "report.md", "v2 body", actor_id=scope.user_id,
                                          expected_sha256=rec1.sha256)
        with self.assertRaises(WorkspaceVersionConflict):
            store.write_workspace_file("ct_th_art", "report.md", "stale", actor_id=scope.user_id,
                                       expected_sha256=rec1.sha256)
        self.assertEqual(rec2.version, 2)

        text, meta, err = store.read_workspace_file("ct_th_art", "report.md")
        self.assertIsNone(err)
        self.assertEqual(text, "v2 body")
        self.assertEqual(meta.version, 2)

        # Historical sha256 read
        old_bytes, old_meta, old_err = store.read_workspace_bytes("ct_th_art", "report.md", sha256=rec1.sha256)
        self.assertIsNone(old_err)
        self.assertEqual(old_bytes, b"v1 body")
        self.assertEqual(old_meta.sha256, rec1.sha256)

        self.assertEqual(len(store.list_workspace_files("ct_th_art")), 1)
        store.delete_workspace_file("ct_th_art", "report.md")
        self.assertEqual(store.list_workspace_files("ct_th_art"), [])

        # Tool output spill & owner isolation
        ctx = ExecutionContext("ct_tr_art", "ct_th_art", scope, "ct_req_art")
        blob = store.save_tool_output(ctx, "search", "0123456789abcdef", "0123")
        page, perr = store.read_tool_output_page(ctx, blob.ref_id, offset=0, limit=8)
        self.assertIsNone(perr)
        self.assertIn("01234567", page)

        other_ctx = ExecutionContext("ct_tr_art", "ct_th_art", other, "ct_req_other")
        _, oerr = store.read_tool_output_page(other_ctx, blob.ref_id, offset=0, limit=8)
        self.assertEqual(oerr, "output_not_found")

        _, bad_page = store.read_tool_output_page(ctx, blob.ref_id, offset=0, limit=0)
        self.assertEqual(bad_page, "invalid_page")

        # Reclamation returns standardized summary dict
        counts = store.reclaim_expired_data(batch_size=10)
        for key in ("tool_outputs", "workspace_files", "upload_versions", "pending_blobs", "traces", "runs"):
            self.assertIn(key, counts)

    def test_contract_concurrent_create_run_single_active(self):
        store = self.make_store()
        scope = AuthScope("contract_conc_run")
        store.create_thread(scope, "ct_th_conc_run", "Conc Run")
        barrier = threading.Barrier(2)

        def attempt(idx: int) -> bool:
            rec = RunRecord(
                f"ct_conc_r_{idx}", "ct_th_conc_run", scope.user_id,
                f"ct_conc_tr_{idx}", f"ct_conc_req_{idx}", status="running",
            )
            barrier.wait(timeout=5)
            ok, _ = store.create_run(rec, scope=scope)
            return ok

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(attempt, (1, 2)))
        self.assertEqual(outcomes, [False, True])

        # Cross-owner create_run must raise LookupError
        other = AuthScope("contract_conc_other")
        foreign = RunRecord("ct_conc_foreign", "ct_th_conc_run", other.user_id, "ct_tr_f", "ct_req_f", status="running")
        with self.assertRaises(LookupError):
            store.create_run(foreign, scope=other)

    def test_contract_concurrent_approval_acquire_and_consume(self):
        store = self.make_store()
        scope = AuthScope("contract_conc_appr")
        store.create_thread(scope, "ct_th_conc_appr", "Conc Appr")
        r1 = RunRecord("ct_run_cappr", "ct_th_conc_appr", scope.user_id, "ct_tr_ca", "ct_req_ca", status="running")
        ok, _ = store.create_run(r1, scope=scope)
        self.assertTrue(ok)
        ctx = ExecutionContext("ct_tr_ca", "ct_th_conc_appr", scope, "ct_req_ca", run_id="ct_run_cappr")

        ticket = store.get_or_create_approval(ctx, "op_conc", "dangerous", "h_conc", {"kind": "approval"})
        store.transition_run_status("ct_run_cappr", expected=("running",), new_status="paused", review_id=ticket.review_id)
        store.begin_approval_resume("ct_run_cappr", ApprovalDecision(ticket.review_id, True, scope.user_id, "go"))

        b_acq = threading.Barrier(2)

        def try_acquire(_: int) -> str:
            b_acq.wait(timeout=5)
            try:
                store.acquire_approval_execution("ct_run_cappr", ticket.review_id)
                return "acquired"
            except RunStateError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            acq_results = sorted(pool.map(try_acquire, (1, 2)))
        self.assertEqual(acq_results, ["acquired", "rejected"])

        loaded = store.get_approval_ticket(ticket.review_id)
        b_con = threading.Barrier(2)

        def try_consume(_: int) -> str:
            b_con.wait(timeout=5)
            err = store.consume_approval(loaded, ctx)
            return "consumed" if err is None else "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            con_results = sorted(pool.map(try_consume, (1, 2)))
        self.assertEqual(con_results, ["consumed", "rejected"])

    def test_contract_reclamation_actually_reaps_expired_artifacts(self):
        store = self.make_store()
        scope = AuthScope("contract_gc_user")
        store.create_thread(scope, "ct_th_gc", "GC Thread")
        store.record_turn_start("ct_th_gc", "ct_tr_gc", "gc")
        ctx = ExecutionContext("ct_tr_gc", "ct_th_gc", scope, "ct_req_gc")

        blob = store.save_tool_output(ctx, "search", "expiring tool output", "expiring", ttl_sec=1)
        store.write_workspace_file("ct_th_gc", "temp.txt", "expiring file", actor_id=scope.user_id, ttl_sec=1)

        time.sleep(1.15)

        # Idle expired workspace file must report file_expired before GC
        text, _, err = store.read_workspace_file("ct_th_gc", "temp.txt")
        self.assertIsNone(text)
        self.assertEqual(err, "file_expired")

        counts = store.reclaim_expired_data(batch_size=50)
        self.assertGreaterEqual(counts["tool_outputs"], 1)
        self.assertGreaterEqual(counts["workspace_files"], 1)

        # Verify actual removal after GC
        _, perr = store.read_tool_output_page(ctx, blob.ref_id, offset=0, limit=100)
        self.assertEqual(perr, "output_not_found")
        self.assertEqual(store.list_workspace_files("ct_th_gc"), [])
