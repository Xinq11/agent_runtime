"""PLG observability base: bounded Loki JSON logs + sync/async PG `agent_spans`."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, contextmanager
import json
import logging
import time
from typing import Any, AsyncIterator, Deque, Dict, Iterator, Optional
import uuid

from agent_runtime.framework.core.contracts import SpanRecord


class ObservabilityHub:
    """Combines bounded structured JSON logs and `agent_spans` tracing (extended by `Telemetry`)."""

    def __init__(self, store: Any, *, emit_stdout_logs: bool = False, max_events: int = 512) -> None:
        self.store = store
        self.loki_events: Deque[Dict[str, Any]] = deque(maxlen=max(32, int(max_events)))
        self._emit_stdout_logs = emit_stdout_logs
        self._logger = logging.getLogger("agent.loki")

    def log_event(self, event: str, trace_id: str, thread_id: str, **fields: Any) -> Dict[str, Any]:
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
        return record

    def _new_span(
        self,
        *,
        trace_id: str,
        operation_name: str,
        service_name: str = "agent-runtime",
        parent_span_id: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
        span_id: Optional[str] = None,
        start_ms: Optional[int] = None,
    ):
        sid = span_id or f"sp_{uuid.uuid4().hex[:10]}"
        sms = start_ms if start_ms is not None else int(time.time() * 1000)
        t0 = time.monotonic()
        rec = SpanRecord(
            trace_id=trace_id,
            span_id=sid,
            parent_span_id=parent_span_id,
            service_name=service_name,
            operation_name=operation_name,
            start_ms=sms,
            duration_ms=0,
            status="ok",
            attributes=dict(attributes or {}),
        )
        return rec, t0, start_ms is not None

    @contextmanager
    def span(
        self,
        *,
        trace_id: str,
        operation_name: str,
        service_name: str = "agent-runtime",
        parent_span_id: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
        span_id: Optional[str] = None,
        start_ms: Optional[int] = None,
    ) -> Iterator[SpanRecord]:
        rec, t0, custom_start = self._new_span(
            trace_id=trace_id,
            operation_name=operation_name,
            service_name=service_name,
            parent_span_id=parent_span_id,
            attributes=attributes,
            span_id=span_id,
            start_ms=start_ms,
        )
        try:
            yield rec
        except asyncio.CancelledError:
            rec.status = "cancelled"
            raise
        except Exception as exc:
            rec.status = "error"
            rec.attributes["error"] = type(exc).__name__
            raise
        finally:
            rec.duration_ms = (
                max(1, int(time.time() * 1000) - rec.start_ms)
                if custom_start
                else max(1, int((time.monotonic() - t0) * 1000))
            )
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
        span_id: Optional[str] = None,
        start_ms: Optional[int] = None,
    ) -> AsyncIterator[SpanRecord]:
        rec, t0, custom_start = self._new_span(
            trace_id=trace_id,
            operation_name=operation_name,
            service_name=service_name,
            parent_span_id=parent_span_id,
            attributes=attributes,
            span_id=span_id,
            start_ms=start_ms,
        )
        try:
            yield rec
        except asyncio.CancelledError:
            rec.status = "cancelled"
            raise
        except Exception as exc:
            rec.status = "error"
            rec.attributes["error"] = type(exc).__name__
            raise
        finally:
            rec.duration_ms = (
                max(1, int(time.time() * 1000) - rec.start_ms)
                if custom_start
                else max(1, int((time.monotonic() - t0) * 1000))
            )
            await asyncio.to_thread(self.store.save_span, rec)
