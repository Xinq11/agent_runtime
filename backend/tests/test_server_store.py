"""Run in CI with the server extra and no PostgreSQL packages."""

import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from agent_runtime import Message, StorageProtocol
from agent_runtime.api.main import create_app


class ServerStoreTests(unittest.TestCase):
    @patch.dict(os.environ, LLM_API_KEY="test")
    def test_http_and_sse_use_injected_store_without_pg(self):
        os.environ.pop("PG_DSN", None)
        store = Mock(spec_set=StorageProtocol)
        store.reap_stale_runs.return_value = 0
        store.list_unclaimed_approval_decisions.return_value = []
        store.create_run.return_value = (True, None)
        store.get_run.side_effect = lambda _: store.create_run.call_args.args[0]
        store.get_summary.return_value = ("", 0)
        store.latest_attachment_hashes.return_value = {}
        store.list_context_messages.return_value = [Message("user", "hello")]
        app = create_app(store=store)
        with TestClient(app) as client:
            runtime = app.state.runtime
            self.assertIs(runtime.store, store)
            store.bootstrap.assert_called_once_with()
            health = client.get("/api/v1/health").json()
            self.assertEqual(health["storage"], "ok")
            self.assertNotIn("postgres", health)
            self.assertNotIn("file_store", health)
            self.assertEqual(health["protocol_version"], "1.1")
            store.check_health.assert_called_once_with()
            runtime.model.generate = AsyncMock(return_value=Message("assistant", "world"))
            response = client.post("/api/v1/chat/sse", json={"message": "hello"})
            self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
            self.assertIn("event: done", response.text)
            self.assertIn("world", response.text)
            store.save_turn_messages.assert_called_once()
