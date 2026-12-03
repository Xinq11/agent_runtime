"""Runtime configuration and async/sync call & span adapters."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
import inspect
import os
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
        async with nullcontext() as sp:
            yield sp
        return
    extra: Dict[str, Any] = {}
    if span_id is not None:
        extra["span_id"] = span_id
    if start_ms is not None:
        extra["start_ms"] = start_ms
    async with obs.aspan(
        trace_id=trace_id,
        operation_name=operation_name,
        parent_span_id=parent_span_id,
        attributes=attributes,
        **extra,
    ) as sp:
        yield sp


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
