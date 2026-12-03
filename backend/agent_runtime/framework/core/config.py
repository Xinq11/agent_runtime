"""Runtime configuration and async/sync call & span adapters."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import inspect
import logging
import os
import sys
from typing import Any, AsyncIterator, Dict, Optional
from uuid import uuid4

from agent_runtime.framework.core.contracts import SpanRecord

DEFAULT_BASE = os.getenv("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
DEFAULT_MODEL = os.getenv("LLM_MODEL", "qwen3.7-plus")

def uid(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


async def call_sync_or_async(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke a sync or async callable without blocking the event loop."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    val = await asyncio.to_thread(fn, *args, **kwargs)
    return await val if inspect.isawaitable(val) else val


def log_event(obs: Any, event: str, trace_id: str, thread_id: str, **fields: Any) -> None:
    """An optional telemetry sink must not change the result of a runtime operation."""
    try:
        sink = getattr(obs, "log_event", None)
        if sink is not None:
            sink(event, trace_id, thread_id, **fields)
    except Exception:
        logging.getLogger(__name__).exception("Could not log %s for trace %s", event, trace_id)


def read_spans(store: Any, trace_id: str) -> Optional[list[SpanRecord]]:
    """Return None when trace history is unavailable, distinct from an empty trace."""
    try:
        return store.list_spans(trace_id)
    except Exception:
        logging.getLogger(__name__).exception("Could not read spans for trace %s", trace_id)
        return None


async def persist_span(store: Any, span: SpanRecord) -> None:
    # A telemetry failure must not replace the outcome or operation ID of a business write.
    try:
        await asyncio.to_thread(store.save_span, span)
    except Exception:
        logging.getLogger(__name__).exception("Could not persist span %s", span.span_id)


@asynccontextmanager
async def open_span_async(
    obs: Any,
    *,
    trace_id: str,
    operation_name: str,
    parent_span_id: Optional[str] = None,
    attributes: Optional[Dict[str, Any]] = None,
    span_id: Optional[str] = None,
    start_ms: Optional[int] = None,
) -> AsyncIterator[Optional[SpanRecord]]:
    """Open `obs.aspan(...)` when available so async nodes never block on PG span writes."""
    if obs is None:
        yield None
        return
    extra: Dict[str, Any] = {}
    if span_id is not None:
        extra["span_id"] = span_id
    if start_ms is not None:
        extra["start_ms"] = start_ms
    try:
        manager = obs.aspan(trace_id=trace_id, operation_name=operation_name,
                            parent_span_id=parent_span_id, attributes=attributes, **extra)
        span = await manager.__aenter__()
    except Exception:
        logging.getLogger(__name__).exception("Could not start span %s", operation_name)
        manager = None
    if manager is None:
        yield None
        return

    exc_info = (None, None, None)
    try:
        yield span
    except BaseException:
        exc_info = sys.exc_info()
        raise
    finally:
        # Give the observer the original exception, but let only the business body
        # decide whether it propagates. A failed exporter cannot replace a receipt.
        try:
            await manager.__aexit__(*exc_info)
        except Exception:
            logging.getLogger(__name__).exception("Could not finish span %s", operation_name)


@dataclass(frozen=True)
class ModelSettings:
    api_key: str
    base_url: str = DEFAULT_BASE
    model: str = DEFAULT_MODEL
    mode: str = "qwen"

    @property
    def effective(self) -> str:
        return self.mode or "qwen"

    def public(self) -> dict:
        return {
            "mode": self.effective,
            "base_url": self.base_url,
            "model": self.model,
            "has_api_key": bool(self.api_key),
        }
