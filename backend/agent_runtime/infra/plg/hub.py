"""PLG observability base: low-cardinality label guard + Loki JSON logs + PG `agent_spans`."""

from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple
import uuid

from agent_runtime.framework.core.contracts import SpanRecord

# Strict low-cardinality Prometheus label guard (never allow trace_id/user_id/session_id)
FORBIDDEN_METRIC_LABELS = frozenset({"trace_id", "session_id", "thread_id", "user_id", "request_id"})


def validate_metric_labels(labels: Dict[str, Any]) -> Tuple[Tuple[str, str], ...]:
    """Reject high-cardinality Prometheus label keys before emitting metrics."""
    bad = set(labels.keys()) & FORBIDDEN_METRIC_LABELS
    if bad:
        raise ValueError(f"High-cardinality Prometheus labels forbidden: {sorted(bad)}")
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


class ObservabilityHub:
    """Combines structured JSON logs and `agent_spans` tracing (extended by `Telemetry`)."""

    def __init__(self, store: Any, *, emit_stdout_logs: bool = False) -> None:
        self.store = store
        self.loki_events: List[Dict[str, Any]] = []
        self._emit_stdout_logs = emit_stdout_logs
        self._logger = logging.getLogger("agent.loki")

    def log_event(self, event: str, trace_id: str, thread_id: str, **fields: Any) -> None:
        record = {
            "ts_ms": int(time.time() * 1000),
            "event": event,
            "trace_id": trace_id,
            "thread_id": thread_id,
            **fields,
        }
        self.loki_events.append(record)
        if self._emit_stdout_logs:
            self._logger.info(json.dumps(record, ensure_ascii=False))

    @contextmanager
    def span(
        self,
        *,
        trace_id: str,
        operation_name: str,
        service_name: str = "agent-runtime",
        parent_span_id: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> Iterator[SpanRecord]:
        span_id = f"sp_{uuid.uuid4().hex[:10]}"
        start_ms = int(time.time() * 1000)
        t0 = time.monotonic()
        rec = SpanRecord(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            service_name=service_name,
            operation_name=operation_name,
            start_ms=start_ms,
            duration_ms=0,
            status="ok",
            attributes=dict(attributes or {}),
        )
        try:
            yield rec
        except Exception as exc:
            rec.status = "error"
            rec.attributes["error"] = type(exc).__name__
            raise
        finally:
            rec.duration_ms = max(1, int((time.monotonic() - t0) * 1000))
            self.store.save_span(rec)
