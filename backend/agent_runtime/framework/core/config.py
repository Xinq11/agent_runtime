"""Runtime configuration, async/sync call adapter, and request-scoped SSE context."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import inspect
import os
from typing import Any
from uuid import uuid4

from agent_runtime.framework.core.contracts import Message, SSEEvent, ToolCall

DEFAULT_BASE = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
DEFAULT_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
BUCKET = os.getenv("MINIO_BUCKET", "agent-artifacts")

PROVIDER_DEFAULT_BASE_URLS = {
    "deepseek": DEFAULT_BASE,
    "openai": "https://api.openai.com/v1",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "compatible": DEFAULT_BASE,
}

sse_meta: ContextVar = ContextVar("sse_meta", default=None)


def uid(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


async def call_sync_or_async(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke a sync or async callable without blocking the event loop."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    val = await asyncio.to_thread(fn, *args, **kwargs)
    return await val if inspect.isawaitable(val) else val


async def publish_sse(event: SSEEvent) -> None:
    """Publish an SSE event to the active `RunEventStream` if attached to this task."""
    meta = sse_meta.get()
    if isinstance(meta, dict) and meta.get("stream") is not None:
        meta["stream"].publish(event)


def unpack_message(data: dict) -> Message:
    return Message(**{**data, "tool_calls": [ToolCall(**tc) for tc in data.get("tool_calls", [])]})


@dataclass(frozen=True)
class ModelSettings:
    api_key: str
    base_url: str = DEFAULT_BASE
    model: str = DEFAULT_MODEL
    mode: str = "deepseek"

    @property
    def effective(self) -> str:
        return self.mode or "deepseek"

    def public(self) -> dict:
        return {
            "mode": self.effective,
            "base_url": self.base_url,
            "model": self.model,
            "has_api_key": bool(self.api_key),
        }
