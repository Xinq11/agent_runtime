"""PLG observability base: bounded Loki JSON logs + sync/async PG `agent_spans`."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager, nullcontext
import json
import logging
import time
from typing import Any, AsyncIterator, Deque, Dict, Iterator, Optional
import uuid

from agent_runtime.framework.core.contracts import SpanRecord


@asynccontextmanager
async def open_span_async(
    obs: Any,
    *,
    trace_id: str,
    operation_name: str,
    parent_span_id: Optional[str] = None,
    attributes: Optional[Dict[str, Any]] = None,
) -> AsyncIterator[Optional[SpanRecord]]:
    """Use `obs.aspan(...)` when available so async execution never blocks on PG `save_span`."""
    if obs is None:
        async with nullcontext() as sp:
            yield sp
        return
    aspan = getattr(obs, "aspan", None)
    if aspan is not None:
        async with aspan(
            trace_id=trace_id,
            operation_name=operation_name,
            parent_span_id=parent_span_id,
            attributes=attributes,
        ) as sp:
            yield sp
        return
    with obs.span(
        trace_id=trace_id,
        operation_name=operation_name,
        parent_span_id=parent_span_id,
        attributes=attributes,
    ) as sp:
        yield sp


class ObservabilityHub:
    """Combines bounded structured JSON logs and `agent_spans` tracing (extended by `Telemetry`)."""

    def __init__(self, store: Any, *, emit_stdout_logs: bool = False, max_events: int = 512) -> None:
        self.store = store
        self.loki_events: Deque[Dict[str, Any]] = deque(maxlen=max(32, int(max_events)))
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

    def _new_span(
        self,
        *,
        trace_id: str,
        operation_name: str,
        service_name: str = "agent-runtime",
        parent_span_id: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
    ):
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
        return rec, t0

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
        rec, t0 = self._new_span(
            trace_id=trace_id,
            operation_name=operation_name,
            service_name=service_name,
            parent_span_id=parent_span_id,
            attributes=attributes,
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

    @asynccontextmanager
    async def aspan(
        self,
        *,
        trace_id: str,
        operation_name: str,
        service_name: str = "agent-runtime",
        parent_span_id: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> AsyncIterator[SpanRecord]:
        rec, t0 = self._new_span(
            trace_id=trace_id,
            operation_name=operation_name,
            service_name=service_name,
            parent_span_id=parent_span_id,
            attributes=attributes,
        )
        try:
            yield rec
        except Exception as exc:
            rec.status = "error"
            rec.attributes["error"] = type(exc).__name__
            raise
        finally:
            rec.duration_ms = max(1, int((time.monotonic() - t0) * 1000))
            await asyncio.to_thread(self.store.save_span, rec)
