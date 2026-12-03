"""Customer telemetry keeps arbitrary tool errors out of metric labels."""
import asyncio
import unittest

from enterprise_expense.telemetry import Telemetry


class ExpenseTelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_events_and_bounded_metric_labels(self):
        obs = Telemetry(None, None, loki_url="")
        await asyncio.wait_for(obs.push(), timeout=1)
        obs.log_event("tool_status", "trace", "thread", known_tool=True, tool="bi_query", status="CUSTOM_123")
        obs.log_event("tool_status", "trace", "other", known_tool=False, tool="unregistered", status="unknown_tool")
        logs = await obs.trace_logs("trace", "thread")
        self.assertEqual([entry["status"] for entry in logs], ["CUSTOM_123"])
        metric = "agent_tool_calls_total"
        self.assertEqual(obs.prom.get_sample_value(metric, {"tool": "bi_query", "status": "custom_error"}), 1)
        self.assertEqual(obs.prom.get_sample_value(metric, {"tool": "unknown", "status": "unknown_tool"}), 1)
        self.assertIsNone(obs.prom.get_sample_value(metric, {"tool": "bi_query", "status": "CUSTOM_123"}))
