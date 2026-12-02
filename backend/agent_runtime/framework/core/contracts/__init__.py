"""Shared core data contracts for the `agent_runtime` SDK (grouped by domain)."""

from agent_runtime.framework.core.contracts.artifacts import (
    ToolOutputBlob,
    WorkspaceFileRecord,
)
from agent_runtime.framework.core.contracts.identity import (
    PROTOCOL_VERSION,
    AuthScope,
    ExecutionContext,
    ProgressCallback,
    RiskLevel,
    SSEEvent,
)
from agent_runtime.framework.core.contracts.messages import (
    Message,
    ToolCall,
    ToolResult,
    canonical_hash,
    estimate_tokens,
    truncate_to_tokens,
)
from agent_runtime.framework.core.contracts.runtime import (
    ApprovalDecision,
    ApprovalTicket,
    ModelNotConfiguredError,
    ReconcileResult,
    RunRecord,
    SpanRecord,
    ToolRunRecord,
    TruncatedToolRequest,
)

__all__ = [
    "PROTOCOL_VERSION",
    "ApprovalDecision",
    "ApprovalTicket",
    "AuthScope",
    "ExecutionContext",
    "Message",
    "ModelNotConfiguredError",
    "ProgressCallback",
    "ReconcileResult",
    "RiskLevel",
    "RunRecord",
    "SpanRecord",
    "SSEEvent",
    "ToolCall",
    "ToolOutputBlob",
    "ToolResult",
    "ToolRunRecord",
    "TruncatedToolRequest",
    "WorkspaceFileRecord",
    "canonical_hash",
    "estimate_tokens",
    "truncate_to_tokens",
]
