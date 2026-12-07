"""Production PLG telemetry: Prometheus metrics + optional async Loki log shipper."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Optional

import httpx
from prometheus_client import CollectorRegistry, Counter, Histogram

from agent_runtime.infra.observability import ObservabilityHub


_METRIC_STATUS_ALLOWLIST = frozenset(
    {
        "ok",
        "error",
        "timeout",
        "write_outcome_unknown",
        "write_receipt_error",
        "cancelled",
        "approval_required",
        "permission_denied",
        "acl_error",
        "max_depth",
        "invalid_args",
        "invalid_page",
        "loop_broken",
        "approval_mismatch",
        "approval_expired",
        "approval_consumed",
        "approval_rejected",
        "approval_pending",
        "tool_error",
        "unknown_tool",
        "running",
    }
)


class Telemetry(ObservabilityHub):
    def __init__(self, store, client: Optional[httpx.AsyncClient], *, loki_url: Optional[str] = None):
        super().__init__(store)
        self.client = client
        self.loki_url = (loki_url if loki_url is not None else os.getenv("LOKI_URL", "")).strip().rstrip("/")
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=2048)
        self.prom = CollectorRegistry()
        self.ttft = Histogram("agent_ttft_seconds", "Time to first model delta", ["mode"], registry=self.prom)
        self.tokens = Counter("agent_tokens", "Model tokens", ["kind", "mode"], registry=self.prom)
        self.prompt_cache_hit_ratio = Histogram(
            "agent_prompt_cache_hit_ratio",
            "Prompt prefix cache hit ratio (0..1)",
            ["mode"],
            buckets=(0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0),
            registry=self.prom,
        )
        self.compaction_duration = Histogram(
            "agent_compaction_duration_seconds",
            "Context compaction duration in seconds",
            ["trigger"],
            registry=self.prom,
        )
        self.compactions = Counter(
            "agent_compactions_total",
            "Context compaction outcomes",
            ["trigger", "outcome"],
            registry=self.prom,
        )
        self.llm_retries = Counter(
            "agent_llm_retries_total",
            "Transient LLM request retries",
            ["mode", "reason"],
            registry=self.prom,
        )
        self.runs_recovered = Counter(
            "agent_runs_recovered_total",
            "Stale zombie runs recovered",
            ["reason"],
            registry=self.prom,
        )
        self.tools = Counter("agent_tool_calls", "Tool outcomes", ["tool", "status"], registry=self.prom)
        self.dropped = Counter("agent_log_drops", "Log entries dropped", registry=self.prom)

    def record_metrics(self, event, fields):
        if event == "llm_usage":
            mode = fields["mode"]
            for kind, key in (("in", "input_tokens"), ("out", "output_tokens"), ("cache_read", "cache_tokens")):
                self.tokens.labels(kind, mode).inc(fields[key])
            if fields["input_tokens"]:
                ratio = fields["cache_tokens"] / fields["input_tokens"]
                self.prompt_cache_hit_ratio.labels(mode).observe(min(1, max(0, ratio)))
        elif event == "llm_first_token":
            self.ttft.labels(fields["mode"]).observe(fields["elapsed_sec"])
        elif event == "llm_retry":
            self.llm_retries.labels(fields["mode"], fields["reason"]).inc()
        elif event == "tool_status":
            status = fields["status"]
            tool = fields["tool"] if fields.get("known_tool") else "unknown"
            self.tools.labels(tool, status if status in _METRIC_STATUS_ALLOWLIST else "custom_error").inc()
        elif event == "context_compacted":
            self.compaction_duration.labels(fields["trigger"]).observe(fields["duration_ms"] / 1000)
            self.compactions.labels(fields["trigger"], fields["outcome"]).inc()
        elif event == "stale_runs_recovered":
            self.runs_recovered.labels(fields["reason"]).inc(fields["count"])

    @staticmethod
    def _default_log_meta(event: str, fields: dict):
        if event == "http_request":
            status = int(fields.get("status_code", 200))
            lvl = "ERROR" if status >= 500 else ("WARN" if status >= 400 else "INFO")
            return lvl, "http.access", f"{fields.get('method', 'GET')} {fields.get('path', '/')} -> {status} ({fields.get('duration_ms', 0)}ms)"
        if event == "server_started":
            return "INFO", "backend.api", f"Backend ready (model={fields.get('model')}, mode={fields.get('mode')}, storage ready)"
        if event == "stale_runs_recovered":
            return "WARN", "agent.lifecycle", f"Recovered {fields.get('count', 0)} stale running run(s) (reason={fields.get('reason', 'lease_expired')})"
        if event == "turn_start":
            return "INFO", "agent.lifecycle", f"Turn started on thread={fields.get('thread_id', '')}"
        if event == "llm_retry":
            return "WARN", "agent.llm", f"Retrying LLM request attempt={fields.get('attempt', 1)} reason={fields.get('reason', 'transient')}"
        if event == "llm_done":
            calls = fields.get("tool_calls") or []
            call_str = f"tool_calls={calls}" if calls else "final_text"
            return "INFO", "agent.llm", f"LLM#{fields.get('step', 1)} ({fields.get('model', 'unknown')}) completed -> {call_str}"
        if event == "tool_status":
            st = str(fields.get("status", "ok"))
            lvl = "WARN" if st == "approval_required" else ("ERROR" if st not in ("ok", "running") else "INFO")
            return lvl, "agent.tool", f"Tool {fields.get('tool', 'unknown')} finished with status={st}"
        if event == "subagent_done":
            return "INFO", "agent.subagent", f"Sub-agent {fields.get('role', 'unknown')} completed in {fields.get('steps', 1)} step(s)"
        if event == "context_compacted":
            return "INFO", "agent.context", f"Context compacted trigger={fields.get('trigger', 'soft')} outcome={fields.get('outcome', 'ok')} msgs={fields.get('folded_messages', 0)}"
        if event == "turn_done":
            return "INFO", "agent.lifecycle", "Turn completed"
        if event == "turn_error":
            return "ERROR", "agent.lifecycle", f"Turn failed: {fields.get('error', 'unknown')}"
        return "INFO", "backend.api", str(fields.get("msg") or event)

    def log_event(self, event: str, trace_id: str, thread_id: str, **fields):
        if event == "http_request" and fields.get("path") == "/metrics":
            return None
        self.record_metrics(event, fields)
        lvl, logger_name, default_msg = self._default_log_meta(event, {"thread_id": thread_id, **fields})
        record = super().log_event(
            event,
            trace_id,
            thread_id,
            level=str(fields.pop("level", lvl)),
            logger=str(fields.pop("logger", logger_name)),
            msg=str(fields.pop("msg", default_msg)),
            **fields,
        )
        if self.loki_url and self.client is not None:
            try:
                self.queue.put_nowait((str(time.time_ns()), json.dumps(record, ensure_ascii=False)))
            except asyncio.QueueFull:
                self.dropped.inc()
        return record

    async def trace_logs(self, trace: str | None, thread_id: str):
        if not trace:
            return []
        local = await super().trace_logs(trace, thread_id)
        remote = []
        if self.loki_url and self.client is not None:
            try:
                res = await self.client.get(
                    f"{self.loki_url}/loki/api/v1/query_range",
                    params={
                        "query": '{service_name="agent-runtime"} | json | trace_id=' + json.dumps(trace) + " | thread_id=" + json.dumps(thread_id),
                        "limit": 50,
                        "direction": "backward",
                        "since": "168h",
                    },
                    timeout=2,
                )
                res.raise_for_status()
                remote = [
                    json.loads(line)
                    for series in res.json()["data"]["result"]
                    for _, line in series["values"]
                ]
            except (httpx.HTTPError, KeyError, ValueError):
                remote = []
        merged = {json.dumps(e, sort_keys=True): e for e in [*remote, *local]}
        return sorted(merged.values(), key=lambda e: e["ts_ms"])[-50:]

    async def push(self):
        if not self.loki_url or self.client is None:
            return
        endpoint = f"{self.loki_url}/loki/api/v1/push"
        while True:
            batch = [await self.queue.get()]
            while not self.queue.empty() and len(batch) < 100:
                batch.append(self.queue.get_nowait())
            for attempt in range(5):
                try:
                    res = await self.client.post(
                        endpoint,
                        json={
                            "streams": [
                                {
                                    "stream": {"service_name": "agent-runtime", "job": "agent-runtime"},
                                    "values": batch,
                                }
                            ]
                        },
                        timeout=3,
                    )
                    res.raise_for_status()
                    break
                except httpx.HTTPError:
                    if attempt < 4:
                        await asyncio.sleep(2 ** attempt)
                    else:
                        self.dropped.inc(len(batch))
            for _ in batch:
                self.queue.task_done()
