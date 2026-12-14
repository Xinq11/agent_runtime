"""Identity, execution context, risk classification, and SSE envelope contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

PROTOCOL_VERSION = "1.1"


class RiskLevel(str, Enum):
    READ = "read"
    WRITE = "write"
    HIGH_RISK = "high_risk"


@dataclass(frozen=True)
class AuthScope:
    """Caller identity & tool scope carried across execution boundaries.

    The SDK kernel only requires `user_id` (defaulting to `"default"`) for session
    ownership isolation plus sub-agent tool narrowing (`allowed_tools`, `allow_write`).
    Business roles and custom attributes (`roles`, `attrs`) are carried opaquely for
    customer `RagProvider` / `SkillProvider` / `AccessController` / `@tool` implementations.
    `allowed_tools=None` means unrestricted; `allowed_tools=()` means zero tools allowed.
    """

    user_id: str = "default"
    roles: Tuple[str, ...] = ()
    allowed_tools: Optional[Tuple[str, ...]] = None
    allow_write: bool = True
    attrs: Tuple[Tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, str) or not self.user_id.strip():
            raise ValueError("AuthScope.user_id must be a non-empty string")
        object.__setattr__(self, "user_id", self.user_id.strip())
        object.__setattr__(self, "roles", tuple(self.roles or ()))
        if self.allowed_tools is not None:
            object.__setattr__(self, "allowed_tools", tuple(self.allowed_tools))
        if isinstance(self.attrs, dict):
            object.__setattr__(self, "attrs", tuple(sorted((str(k), v) for k, v in self.attrs.items())))
        else:
            object.__setattr__(self, "attrs", tuple((str(k), v) for k, v in (self.attrs or ())))

    def narrowed(
        self,
        *,
        allowed_tools: Tuple[str, ...],
        allow_write: bool = False,
    ) -> "AuthScope":
        """Monotonic permission narrowing: sub-agents can only shrink scope, never expand."""
        if self.allowed_tools is not None:
            intersected = tuple(sorted(set(self.allowed_tools) & set(allowed_tools)))
        else:
            intersected = tuple(sorted(set(allowed_tools)))
        return AuthScope(
            user_id=self.user_id,
            roles=self.roles,
            allowed_tools=intersected,
            allow_write=self.allow_write and allow_write,
            attrs=self.attrs,
        )


@dataclass
class SSEEvent:
    """Standard Server-Sent Event envelope pushed to pluggable frontend clients."""

    event: str  # meta | message_saved | token | step_saved | subagent_status | tool_status | approval_required | done | cancelled | error
    data: Dict[str, Any]
    ts_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    run_id: str = ""
    seq: int = 0
    schema_version: str = PROTOCOL_VERSION

    def to_envelope(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id or str(self.data.get("run_id") or ""),
            "seq": self.seq,
            "type": self.event,
            "timestamp": self.ts_ms,
            "payload": self.data,
        }

    def to_sse_wire(self) -> str:
        body = json.dumps(self.to_envelope(), ensure_ascii=False)
        lines = []
        if self.seq > 0:
            lines.append(f"id: {self.seq}")
        lines.append(f"event: {self.event}")
        lines.append(f"data: {body}")
        return "\n".join(lines) + "\n\n"


ProgressCallback = Callable[[SSEEvent], Awaitable[None]]


@dataclass
class ExecutionContext:
    """Per-request identity, cancellation, and middleware state."""

    trace_id: str
    thread_id: str
    auth_scope: AuthScope
    request_id: str
    run_id: str = ""
    op_key: Optional[str] = None
    tool_call_id: str = ""
    agent_name: str = "main_agent"
    model_name: str = ""
    depth: int = 0
    max_depth: int = 1
    parent_span_id: Optional[str] = None
    on_event: Optional[ProgressCallback] = None
    is_cancelled: Optional[Callable[[], bool]] = None
    # Provider-reported input usage for the current model attempt, when available.
    prompt_tokens: Optional[int] = None
    run_token_budget: Optional[int] = None
    approval_reason: str = ""
    attachment_hashes: Dict[str, str] = field(default_factory=dict)
    # Last successful read or write per path in this run. Attachment pins stay immutable.
    edit_hashes: Dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    # Derived sub-agents and resumed phases get a fresh context with their own permissions.
    extra_contexts: Optional[List[str]] = field(default=None, init=False, repr=False, compare=False)
    _run_tokens_used: list[int] = field(default_factory=lambda: [0], repr=False, compare=False)

    def check_cancelled(self) -> bool:
        return bool(self.is_cancelled and self.is_cancelled())

    @property
    def run_tokens_used(self) -> int:
        return self._run_tokens_used[0]

    def record_run_tokens(self, tokens: int) -> int:
        if tokens > 0:
            self._run_tokens_used[0] += int(tokens)
        return self._run_tokens_used[0]

    def token_budget_exceeded(self) -> bool:
        return bool(
            self.run_token_budget is not None
            and self.run_token_budget > 0
            and self._run_tokens_used[0] >= self.run_token_budget
        )

    async def emit(self, event: str, data: Dict[str, Any]) -> None:
        if self.on_event is not None:
            await self.on_event(SSEEvent(event=event, data=data, run_id=self.run_id))

    def derive_subagent(
        self,
        *,
        agent_name: str,
        allowed_tools: Tuple[str, ...],
        parent_span_id: str,
        model_name: Optional[str] = None,
    ) -> "ExecutionContext":
        return ExecutionContext(
            trace_id=self.trace_id,
            thread_id=self.thread_id,
            auth_scope=self.auth_scope.narrowed(
                allowed_tools=allowed_tools,
                allow_write=False,
            ),
            request_id=self.request_id,
            run_id=self.run_id,
            tool_call_id=self.tool_call_id,
            agent_name=agent_name,
            model_name=model_name if model_name is not None else self.model_name,
            depth=self.depth + 1,
            max_depth=self.max_depth,
            parent_span_id=parent_span_id,
            run_token_budget=self.run_token_budget,
            attachment_hashes=self.attachment_hashes.copy(),
            on_event=self.on_event,
            is_cancelled=self.is_cancelled,
            _run_tokens_used=self._run_tokens_used,
        )
