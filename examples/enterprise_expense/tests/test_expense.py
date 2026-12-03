"""Integration coverage for the independently installed expense example."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import Mock

from agent_runtime import (
    AgentMiddleware, AgentRuntimeApp, ApprovalDecision, AuthScope, ExecutionContext, ToolCall,
)
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.core.config import uid
from agent_runtime.framework.core.contracts import Message
from agent_runtime.framework.core.runs import RunStateError
from enterprise_expense import EnterpriseExpensePlugin
from enterprise_expense.tools import create_expense_tools
from tests._pg_harness import EchoTestModel, get_test_store, reset_test_db


def _expense_test_router(ctx, last_user, tool_msgs, tool_names):
    """Test-only scripted LLM router for deterministic expense integration tests."""
    if ctx.agent_name == "bi_analyst":
        if not tool_msgs and "bi_query" in tool_names:
            return Message(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id=uid("tc"), name="bi_query", args={"region": "华东", "quarter": "Q3"})],
            )
        summary = tool_msgs[-1].content[:360] if tool_msgs else "无数据"
        return Message(role="assistant", content=f"【BI 子代理结论】¥82,000。摘要：{summary}")

    if "LOOP_TEST" in last_user:
        if any("loop_broken" in m.content or "连续" in m.content for m in tool_msgs):
            return Message(role="assistant", content="工具连续无进展已触发熔断，停止重试。")
        return Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=uid("tc"), name="flaky_lookup", args={"id": "X-999"})],
        )

    if "超标" in last_user and "审批" in last_user:
        called = {m.name for m in tool_msgs}
        if not tool_msgs:
            calls = []
            if "call_bi_analyst" in tool_names:
                calls.append(ToolCall(id=uid("tc"), name="call_bi_analyst", args={"goal": "统计华东区 Q3 超标"}))
            if "search_knowledge" in tool_names:
                calls.append(ToolCall(id=uid("tc"), name="search_knowledge", args={"query": "差旅住宿标准"}))
            return Message(role="assistant", content="", tool_calls=calls)
        if "submit_approval" not in called and "submit_approval" in tool_names:
            return Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(
                        id=uid("tc"),
                        name="submit_approval",
                        args={"title": "华东区 Q3 差旅超标整改审批", "amount": 82000, "region": "华东"},
                    )
                ],
            )
        approval_msg = next((m.content for m in tool_msgs if m.name == "submit_approval"), "")
        return Message(role="assistant", content=f"已完成核查与审批：{approval_msg}")

    if "全量明细" in last_user:
        if not tool_msgs and "bi_query" in tool_names:
            return Message(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(id=uid("tc"), name="bi_query", args={"region": "华东", "quarter": "Q3", "verbose": True})
                ],
            )
        if len(tool_msgs) == 1 and "ref_id=" in tool_msgs[0].content and "read_tool_output" in tool_names:
            ref_part = tool_msgs[0].content.split("ref_id=")[1].split()[0].strip("])|,")
            return Message(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id=uid("tc"), name="read_tool_output", args={"ref_id": ref_part, "offset": 0, "limit": 300})],
            )
        return Message(role="assistant", content=f"已分页读取：{tool_msgs[-1].content[:180]}")

    return Message(role="assistant", content=f"已收到：{last_user}")


def build_full_app(
    *,
    budget: Optional[ContextBudget] = None,
    loop_limit: int = 3,
    middlewares: Optional[List[AgentMiddleware]] = None,
):
    approval_writes: List[Dict[str, Any]] = []
    app = AgentRuntimeApp(
        model=EchoTestModel(router=_expense_test_router),
        store=get_test_store(),
        extensions=[
            EnterpriseExpensePlugin(approval_writes=approval_writes),
        ],
        budget=budget,
        loop_limit=loop_limit,
        middlewares=middlewares or (),
    )
    app.bootstrap_extensions()
    return app, approval_writes


class TestExpensePlugin(unittest.TestCase):
    def setUp(self):
        reset_test_db()

    def test_01_high_risk_approval_interrupt_resume_and_idempotency(self):
        async def _run():
            app, approval_writes = build_full_app()
            scope = AuthScope(user_id="u_alice", roles=("employee",))
            ctx = ExecutionContext(
                trace_id=uid("tr"),
                thread_id="th_test_1",
                request_id="req_t1",
                auth_scope=scope,
            )
            paused = await app.run_turn("查华东区 Q3 差旅超标并起草审批", ctx=ctx)
            self.assertIn("__interrupt__", paused)
            self.assertEqual(len(approval_writes), 0)

            ticket = paused["__interrupt__"][0]
            review_id = ticket["review_id"]
            op_key = ticket["op_key"]

            done = await app.resume_approval(
                thread_id="th_test_1",
                decision=ApprovalDecision(review_id=review_id, approved=True, approver_id="mgr_bob"),
                scope=scope,
            )
            self.assertNotIn("__interrupt__", done)
            self.assertIn("APR_", done["final_answer"])
            self.assertEqual(len(approval_writes), 1)

            self.assertEqual(approval_writes[0]["op_key"], op_key)
            with self.assertRaises(RunStateError):
                await app.resume_approval(thread_id=ctx.thread_id, scope=scope,
                                          decision=ApprovalDecision(review_id, True, scope.user_id))
            self.assertEqual(len(approval_writes), 1)

            spans = app.obs.store.list_spans(ctx.trace_id)
            op_names = [s.operation_name for s in spans]
            self.assertTrue(any(n == "chat" for n in op_names))
            self.assertIn("subagent:bi_analyst", op_names)
            self.assertIn("tool:call_bi_analyst", op_names)
            self.assertIn("tool:bi_query", op_names)
            self.assertTrue(any(n == "tool:search_knowledge" for n in op_names))

        asyncio.run(_run())

    def test_oa_write_keeps_event_loop_responsive(self):
        async def check():
            loop = asyncio.get_running_loop()
            released = threading.Event()
            receipt = {"approval_id": "APR-1"}

            def waiting_rows(sql, params):
                # Only the event loop can release this simulated database wait.
                loop.call_soon_threadsafe(released.set)
                self.assertTrue(released.wait(timeout=2), "OA write blocked the event loop")
                return [receipt]

            store = Mock()
            store.rows.side_effect = waiting_rows
            submit = next(t for t in create_expense_tools(store) if t.name == "submit_approval")
            ctx = ExecutionContext(trace_id="trace", thread_id="thread", request_id="request",
                                   auth_scope=AuthScope("alice"), op_key="approved-operation")
            result = await submit.handler({"title": "Q3", "amount": 52, "region": "华东"}, ctx)
            self.assertEqual(result, receipt)
            self.assertEqual(store.rows.call_args.args[1][3], ctx.op_key)
            store.rows.assert_called_once()

        asyncio.run(check())

    def test_legacy_oa_receipts_survive_upgrade_and_follow_thread_deletion(self):
        app, _ = build_full_app()
        store = app.store
        scope = AuthScope("u_alice", ("employee",))
        store.create_thread(scope, "legacy_thread", "Historical approval")
        with store.transaction() as cur:
            cur.execute(
                "ALTER TABLE oa_approvals DROP CONSTRAINT oa_approvals_thread_id_fkey, "
                "ADD FOREIGN KEY (thread_id) REFERENCES agent_threads"
            )
            cur.execute(
                "INSERT INTO oa_approvals(approval_id,thread_id,applicant,op_key,title,region,amount) "
                "VALUES ('receipt','legacy_thread','u_alice','old_key','Report','HQ',5)"
            )
        app.bootstrap_extensions()
        self.assertEqual(store.rows("SELECT approval_id FROM oa_approvals"), [{"approval_id": "receipt"}])
        self.assertTrue(store.delete_thread(scope, "legacy_thread"))
        self.assertEqual(store.rows("SELECT approval_id FROM oa_approvals"), [])

    def test_expense_summary_reconciles_to_details(self):
        from collections import Counter

        async def check():
            query = create_expense_tools(None)[0]
            args = {"region": "华东区", "quarter": "Q3"}
            details = await query.handler({**args, "verbose": True}, None)
            summary = await query.handler(args, None)
            counts, monthly, categories = Counter(), Counter(), Counter()
            amounts = []
            for line in details.splitlines():
                fields = line.split(" | ")
                amount = int(fields[-1].removeprefix("超标 ¥").replace(",", ""))
                amounts.append(amount)
                counts[fields[3]] += 1
                monthly[fields[3]] += amount
                categories[fields[4]] += amount
            self.assertIn(f"共 {len(amounts)} 笔，合计 ¥{sum(amounts):,}，最高单笔 ¥{max(amounts):,}", summary)
            for month, amount in monthly.items():
                self.assertIn(f"{month} {counts[month]} 笔 ¥{amount:,}", summary)
            for category, amount in categories.items():
                self.assertIn(f"{category} ¥{amount:,}", summary)
        asyncio.run(check())

    def test_02_truncation_spill_and_cross_user_acl_denial(self):
        async def _run():
            app, _writes = build_full_app()
            app.gateway.max_result_tokens = 140
            alice_scope = AuthScope(user_id="u_alice", roles=("employee",))
            ctx = ExecutionContext(
                trace_id=uid("tr"),
                thread_id="th_test_2",
                request_id="req_t2",
                auth_scope=alice_scope,
            )
            res = await app.run_turn("帮我拉取全量明细", ctx=ctx)
            self.assertIn("ROW#001", res["final_answer"])

            ref_rows = app.store.rows("SELECT ref_id FROM tool_outputs WHERE thread_id=%s", ("th_test_2",))
            ref_ids = [r["ref_id"] for r in ref_rows]
            self.assertEqual(len(ref_ids), 1)
            ref_id = ref_ids[0]

            mallory_ctx = ExecutionContext(
                trace_id=uid("tr"),
                thread_id="th_other",
                request_id="req_other",
                auth_scope=AuthScope(user_id="u_mallory", roles=("employee",)),
            )
            page, err = app.store.read_tool_output_page(mallory_ctx, ref_id)
            self.assertIsNone(page)
            self.assertEqual(err, "output_not_found")

        asyncio.run(_run())

    def test_05_subagent_max_depth_and_readonly_isolation(self):
        async def _run():
            app, _writes = build_full_app()
            scope = AuthScope(
                user_id="u_alice",
                roles=("employee",),
                allowed_tools=("call_bi_analyst", "bi_query"),
            )
            nested_ctx = ExecutionContext(
                trace_id=uid("tr"),
                thread_id="th_depth",
                request_id="req_depth",
                auth_scope=scope,
                depth=1,
                max_depth=1,
            )
            res = await app.gateway.execute_one(
                ToolCall(id="tc_d1", name="call_bi_analyst", args={"goal": "递归派活"}),
                nested_ctx,
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.error_code, "max_depth")

            sub_ctx = nested_ctx.derive_subagent(
                agent_name="bi_analyst",
                allowed_tools=("bi_query", "submit_approval"),
                parent_span_id="sp_1",
            )
            self.assertFalse(sub_ctx.auth_scope.allow_write)

        asyncio.run(_run())

    def test_06_loop_breaker_and_cursor_compaction(self):
        async def _run():
            app, _writes = build_full_app(
                budget=ContextBudget(max_window_tokens=12000, reserve_output_tokens=1000),
                loop_limit=2,
            )
            ctx = ExecutionContext(
                trace_id=uid("tr"),
                thread_id="th_loop",
                request_id="req_loop",
                auth_scope=AuthScope(user_id="u1", roles=("employee",)),
            )
            app.store.create_thread(ctx.auth_scope, ctx.thread_id, "历史对话")
            app.store.save_turn_messages(
                ctx.thread_id,
                "tr_seed",
                [
                    Message("user", "之前确认了哪些事项？"),
                    Message("assistant", "记录" * 2400),
                ],
                step_key="seed",
            )
            old_end = app.store.list_messages(ctx.thread_id)[-1].msg_id
            res = await app.run_turn("LOOP_TEST", ctx=ctx)
            self.assertIn("熔断", res["final_answer"])

            await app.compactor.drain()
            summary, cursor = app.store.get_summary("th_loop")
            self.assertEqual(cursor, old_end)
            self.assertTrue(len(summary) > 0)

        asyncio.run(_run())

    def test_11_run_service_abort_blocks_stale_approval_resume(self):
        async def _run():
            app, _writes = build_full_app()
            scope = AuthScope("u_alice", ("employee",))
            ctx = ExecutionContext(trace_id=uid("tr"), thread_id="th_abort_1", request_id=uid("req"), auth_scope=scope)

            paused = await app.run_turn("查华东区 Q3 差旅超标并起草审批", ctx=ctx)
            self.assertIn("__interrupt__", paused)
            run_id = paused["run_id"]
            review_id = paused["__interrupt__"][0]["review_id"]

            # User aborts while paused awaiting approval
            aborted = await app.abort_run(scope=scope, run_id=run_id)
            self.assertEqual(aborted.status, "cancelled")

            # Stale approval resume MUST be rejected once cancelled!
            with self.assertRaises(RunStateError):
                await app.resume_approval(
                    thread_id="th_abort_1",
                    decision=ApprovalDecision(review_id=review_id, approved=True, approver_id="mgr_bob"),
                    scope=scope,
                )

            # New run on the same thread is allowed after previous run is cancelled
            next_turn = await app.run_turn("你好", thread_id="th_abort_1", scope=scope)
            self.assertTrue(next_turn["final_answer"])

        asyncio.run(_run())

    def test_13_consistency_regressions_op_key_expired_ticket_and_unique_oss_keys(self):
        async def _run():
            app, approval_writes = build_full_app()
            scope = AuthScope(user_id="u_alice", roles=("employee",))
            ctx = ExecutionContext(
                trace_id=uid("tr"),
                thread_id="th_reg_1",
                request_id="req_reg_1",
                auth_scope=scope,
            )
            paused = await app.run_turn("查华东区 Q3 差旅超标并起草审批", ctx=ctx)
            ticket = paused["__interrupt__"][0]
            run_id = paused["run_id"]
            review_id = ticket["review_id"]

            # Expired approval ticket MUST fail cleanly WITHOUT stranding run in `running`
            with app.store.transaction() as cur:
                cur.execute(
                    "UPDATE tool_approvals SET expires_at = to_timestamp(1) WHERE review_id=%s",
                    (review_id,),
                )
            with self.assertRaisesRegex(RunStateError, "审批已过期"):
                await app.resume_approval(thread_id=ctx.thread_id, scope=scope,
                                          decision=ApprovalDecision(review_id, True, scope.user_id))
            self.assertEqual(app.store.get_run(run_id).status, "cancelled")
            self.assertFalse(approval_writes)
            self.assertEqual(app.store.rows("SELECT approval_id FROM oa_approvals"), [])
            self.assertTrue(any("审批已过期" in m.content for m in app.store.list_messages(ctx.thread_id)))

            # Repeated writes to same logical path produce distinct immutable OSS keys & monotonic versions
            app.store.create_thread(AuthScope(user_id="u_alice"), "th_reg_ws", "工作区版本")
            r1 = app.store.write_workspace_file("th_reg_ws", "out.md", "v1", actor_id="u_alice")
            r2 = app.store.write_workspace_file("th_reg_ws", "out.md", "v2", actor_id="u_alice")
            self.assertEqual((r1.version, r2.version), (1, 2))
            self.assertNotEqual(r1.oss_key, r2.oss_key)

        asyncio.run(_run())
