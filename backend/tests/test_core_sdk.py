"""Run against the installed core wheel in CI, without any extras or database."""

import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_runtime import AgentRuntimeApp, Message, PgOssStore, StorageProtocol


class CoreSdkTests(unittest.IsolatedAsyncioTestCase):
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
