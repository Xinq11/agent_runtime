"""Durable run, approval ticket, idempotent tool run, and trace span records."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


class ModelNotConfiguredError(ValueError):
    """Raised when no LLM API key is configured for the active provider."""


class WriteReconciliationRequired(RuntimeError):
    """Stop dispatch until the downstream receipt has been checked."""

    def __init__(self, message: str, op_key: str):
        super().__init__(message)
        self.op_key = op_key


class WriteOutcomeUnknown(WriteReconciliationRequired):
    """The downstream write may have taken effect."""


class WriteReceiptError(WriteReconciliationRequired):
    """The write handler returned but its receipt could not be processed."""


class TruncatedToolRequest(ValueError):
    """Provider explicitly ended a tool batch at its output limit before publishing text."""


@dataclass
class ApprovalTicket:
    review_id: str
    thread_id: str
    actor_id: str
    op_key: str
    tool_name: str
    args_hash: str
    summary: Dict[str, Any]
    expires_at: float
    decision: str = "pending"  # pending | approved | rejected
    approver_id: Optional[str] = None
    consumed_at: Optional[float] = None
    run_id: str = ""
    reason: str = ""


@dataclass
class ApprovalDecision:
    review_id: str
    approved: bool
    approver_id: str
    reason: str = ""


@dataclass
class RunRecord:
    """Durable conversation turn run record backing concurrency control & safe Abort."""

    run_id: str
    thread_id: str
    actor_id: str
    trace_id: str
    request_id: str
    status: str = "running"  # running | paused | completed | cancelled | failed
    cancel_requested_at: Optional[float] = None
    error_detail: Optional[str] = None
    model_name: str = ""
    depth: int = 0
    max_depth: int = 1


@dataclass
class SpanRecord:
    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    service_name: str
    operation_name: str
    start_ms: int
    duration_ms: int
    status: str = "ok"
    attributes: Dict[str, Any] = field(default_factory=dict)
