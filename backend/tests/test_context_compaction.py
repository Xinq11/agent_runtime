"""Regression coverage for the two compaction thresholds and user-turn boundaries."""
import asyncio
import subprocess
import sys
from dataclasses import replace
import unittest
from unittest.mock import AsyncMock, Mock

from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.core.contracts import AuthScope, ExecutionContext, Message, ToolCall, estimate_tokens


class History:
    def __init__(self):
        self.messages = []
        self.summary = ("", 0)

    def get_summary(self, thread):
        return self.summary

    def list_messages(self, thread, after):
        return [m for m in self.messages if m.msg_id > after]

    list_context_messages = list_messages

    def save_summary_if_current(self, thread, text, cursor, *, expected_cursor=None):
        if expected_cursor is not None and self.summary[1] != expected_cursor:
            return False
        self.summary = (text, cursor)
        return True


class TestContextCompaction(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = History()
        self.ctx = ExecutionContext(trace_id="trace", thread_id="thread", request_id="req",
                                    auth_scope=AuthScope("user"))
        self.budget = ContextBudget(max_window_tokens=2000, reserve_output_tokens=200,
                                    max_extra_context_tokens=100, max_summary_tokens=100)
        self.compactor = SessionCompactor(self.store, None, self.budget)

    async def prepare(self, overhead=0, extras=()):
        return await self.compactor.prepare(
            self.ctx, system_prompt="sys", wire_overhead=overhead,
            summary=self.store.summary[0], cursor=self.store.summary[1],
            recent=self.store.list_messages("thread", self.store.summary[1]), extras=extras,
        )

    def test_drain_yields_to_queued_cleanup_for_finished_tasks(self):
        # A spinning event loop also prevents asyncio timeouts from firing.
        subprocess.run([sys.executable, "-c", """
import asyncio
from types import SimpleNamespace
from agent_runtime.framework.context.compaction import SessionCompactor

async def finished():
    pass

async def main():
    compactor = SessionCompactor(None, None, None)
    task = compactor._start(SimpleNamespace(thread_id="t"), finished())
    await asyncio.sleep(0)
    assert task.done() and compactor.tasks
    await compactor.drain()
    assert not compactor.tasks

asyncio.run(main())
"""], check=True, timeout=5)

    async def test_only_current_visuals_count_toward_the_model_window(self):
        refs = [{"path": "uploads/page.png"}] * 2
        self.store.messages = [
            Message("user", "旧图", msg_id=1, metadata={"trace_id": "old", "visuals": refs}),
            Message("user", "继续", msg_id=2, metadata={"trace_id": self.ctx.trace_id}),
        ]
        inputs, stats = await self.prepare()
        self.assertFalse(stats["emergency"])
        self.assertFalse(any(m.metadata.get("visuals") for m in inputs))
        self.assertEqual(self.store.messages[0].metadata["visuals"], refs)
        async def snapshot(trace):
            return await self.compactor.budget_snapshot(
                "thread", system_prompt="sys", wire_overhead=0, summary_text="", cursor=0,
                active_trace_id=trace,
            )
        current = await snapshot(self.ctx.trace_id)
        old = await snapshot("old")
        self.assertEqual(old["active_tokens"] - current["active_tokens"], 2000)

    async def test_many_short_turns_below_soft_limit_do_not_compact(self):
        self.store.messages = [Message("user" if i % 2 else "assistant", "ok", msg_id=i)
                               for i in range(1, 41)]
        self.compactor.schedule(self.ctx, fixed_tokens=20)
        await self.compactor.drain()
        self.assertEqual(self.store.summary, ("", 0))

    async def test_running_soft_compaction_is_reused_under_hard_pressure(self):
        self.store.messages = [
            Message("user", "上次任务", msg_id=1),
            Message("assistant", "", [ToolCall("id", "lookup", {})], msg_id=2),
            Message("tool", "x" * 4800, tool_call_id="id", msg_id=3),
            Message("assistant", "核验结束", msg_id=4),
            Message("user", "现在的问题", msg_id=5),
        ]
        started, release = asyncio.Event(), asyncio.Event()

        async def summarize(**kwargs):
            started.set()
            await release.wait()
            kwargs["ctx"].check_cancelled()
            return Message("assistant", "先前任务已核验")

        model = AsyncMock()
        model.config = None
        model.generate.side_effect = summarize
        self.compactor.model = model
        parent_cancel_check = Mock(return_value=False)
        self.ctx.is_cancelled = parent_cancel_check
        self.compactor.schedule(self.ctx, fixed_tokens=100)
        await asyncio.wait_for(started.wait(), 2)
        self.compactor.schedule(self.ctx, fixed_tokens=100)
        pending = asyncio.create_task(self.prepare(overhead=700))
        await asyncio.sleep(0)
        self.assertFalse(pending.done())
        release.set()
        inputs, stats = await pending
        self.assertEqual(self.store.summary[1], 4)
        self.assertEqual(len(self.store.messages), 5)
        self.assertEqual(inputs[-1].content, "现在的问题")
        self.assertIn("先前任务已核验", inputs[1].content)
        self.assertEqual(stats["summary_cursor"], 4)
        model.generate.assert_awaited_once()
        parent_cancel_check.assert_not_called()
        self.assertIs(self.ctx.is_cancelled, parent_cancel_check)

    async def test_full_summary_leaves_room_for_new_receipt_on_fallback(self):
        self.store.summary = ("原约束：人民币。" + "x" * 400, 1)
        self.store.messages = [
            Message("user", "提交审批", msg_id=2),
            Message("tool", "x" * 4800, msg_id=3),
            Message("assistant", "审批回执 APR-731", msg_id=4),
            Message("user", "回执号是多少？", msg_id=5),
        ]
        model = AsyncMock()
        model.config = None
        model.generate.side_effect = RuntimeError("summarizer unavailable")
        self.compactor.model = model
        with self.assertLogs("agent_runtime.framework.context.compaction", level="WARNING"):
            self.compactor.schedule(self.ctx, fixed_tokens=20)
            await self.compactor.drain()
        summary, cursor, recent = await self.compactor.load("thread")
        self.assertEqual(cursor, 4)
        self.assertIn("人民币", summary)
        self.assertIn("APR-731", summary)
        self.assertLessEqual(estimate_tokens(summary), self.budget.max_summary_tokens)
        self.assertEqual([m.msg_id for m in recent], [5])

    async def test_zero_summary_budget_keeps_durable_history(self):
        self.compactor.budget = replace(self.budget, max_summary_tokens=0)
        self.store.messages = [
            Message("user", "x" * 6000, msg_id=1),
            Message("user", "next", msg_id=2),
        ]
        self.compactor.schedule(self.ctx, fixed_tokens=20)
        await self.compactor.drain()
        self.assertEqual(self.store.summary, ("", 0))
        _, stats = await self.prepare(overhead=500)
        self.assertTrue(stats["emergency"])
        self.assertEqual(stats["summary_cursor"], 0)

    async def test_hard_pressure_uses_temporary_summary_and_keeps_current_user(self):
        self.store.messages = [
            Message("user", "old", msg_id=1), Message("assistant", "a" * 5000, msg_id=2),
            Message("user", "b" * 6570, msg_id=3),
        ]
        inputs, stats = await self.prepare(overhead=60, extras=["background"])
        self.assertTrue(stats["emergency"])
        self.assertLessEqual(stats["input_tokens_est"], self.budget.max_input_tokens)
        self.assertEqual(inputs[-1].content, self.store.messages[-1].content)
        self.assertIn("CONVERSATION_SUMMARY", inputs[1].content)
        self.assertEqual(self.store.summary, ("", 0))
        self.store.messages[-1].content *= 2
        with self.assertRaisesRegex(ValueError, "分段"):
            await self.prepare(overhead=60)

    async def test_cancelled_request_survives_model_and_fallback_compaction(self):
        for use_model in (True, False):
            with self.subTest(use_model=use_model):
                self.store.summary = ("", 0)
                meta = {"trace_id": "stopped", "user_aborted_run": True}
                self.store.messages = [
                    Message("user", "写 Q3 报告", msg_id=1, metadata=meta),
                    Message("assistant", "", [ToolCall("q", "lookup", {})], msg_id=2, metadata=meta),
                    Message("tool", "核验结果 " * 700, tool_call_id="q", msg_id=3, metadata=meta),
                    Message("user", "hi", msg_id=4),
                ]
                model = AsyncMock()
                model.config = None
                model.generate.return_value = Message("assistant", "数据已核验。")
                self.compactor.model = model if use_model else None
                self.compactor.schedule(self.ctx, fixed_tokens=20)
                await self.compactor.drain()
                summary, cursor = self.store.summary
                self.assertEqual(cursor, 3)
                self.assertIn('已取消（须明确要求才继续）："写 Q3 报告"', summary)
                if use_model:
                    transcript = model.generate.await_args.kwargs["messages"][-1].content
                    self.assertIn("用户已中止该轮任务", transcript)
                self.store.messages += [Message("assistant", "x" * 7000, msg_id=5),
                                        Message("user", "继续写报告", msg_id=6)]
                self.compactor.schedule(self.ctx, fixed_tokens=20)
                await self.compactor.drain()
                self.assertEqual(self.store.summary[1], 5)
                inputs, _ = await self.prepare()
                self.assertIn("只有用户明确要求继续，才恢复执行", inputs[0].content)
                self.assertIn('已取消（须明确要求才继续）："写 Q3 报告"', inputs[1].content)
                self.assertEqual(inputs[-1].content, "继续写报告")
