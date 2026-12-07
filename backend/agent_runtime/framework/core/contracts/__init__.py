"""Shared core data contracts for the `agent_runtime` SDK (grouped by domain)."""

from agent_runtime.framework.core.contracts.artifacts import (
    StorageQuotaExceeded,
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
    RunRecord,
    SpanRecord,
    TruncatedToolRequest,
    WriteOutcomeUnknown,
    WriteReceiptError,
    WriteReconciliationRequired,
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
    "RiskLevel",
    "RunRecord",
    "SpanRecord",
    "SSEEvent",
    "StorageQuotaExceeded",
    "ToolCall",
    "ToolOutputBlob",
    "ToolResult",
    "TruncatedToolRequest",
    "WriteOutcomeUnknown",
    "WriteReceiptError",
    "WriteReconciliationRequired",
    "WorkspaceFileRecord",
    "canonical_hash",
    "estimate_tokens",
    "truncate_to_tokens",
]
