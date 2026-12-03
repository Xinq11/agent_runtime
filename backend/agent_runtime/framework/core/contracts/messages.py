"""Message, tool invocation, hashing, and token estimation primitives."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Dict, List, Optional

from .runtime import WriteOutcomeUnknown, WriteReceiptError


@dataclass
class ToolCall:
    id: str
    name: str
    args: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Message:
    """Framework-agnostic chat message for OpenAI-compatible model requests."""

    role: str  # system | user | assistant | tool
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    tool_call_id: Optional[str] = None
    name: Optional[str] = None
    msg_id: Optional[int] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolResult:
    tool_call_id: str
    tool_name: str
    content: str
    ok: bool = True
    truncated: bool = False
    ref_id: Optional[str] = None
    error_code: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def raise_for_write_failure(self) -> None:
        if self.error_code == "write_outcome_unknown":
            raise WriteOutcomeUnknown(self.content, self.metadata["op_key"])
        if self.error_code == "write_receipt_error":
            raise WriteReceiptError(self.content, self.metadata["op_key"])


class AttachmentVersionUnavailable(ValueError):
    """The uploaded revision selected for this turn is no longer available."""

    code = "attachment_version_unavailable"


def canonical_hash(obj: Any) -> str:
    """Deterministic SHA-256 hash used for argument/policy/schema fingerprinting."""
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Fast conservative token estimator (handles mixed Chinese + ASCII)."""
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, (ascii_chars // 4) + int(non_ascii * 1.5))


def truncate_to_tokens(text: str, budget_tokens: int, *, suffix: str = "") -> str:
    """Binary-search prefix truncation bounded by `estimate_tokens`."""
    if budget_tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= budget_tokens:
        return text
    if suffix and estimate_tokens(suffix) > budget_tokens:
        suffix = ""
    low, high = 0, min(len(text), 4 * budget_tokens + 3)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(text[:mid] + suffix) <= budget_tokens:
            low = mid
        else:
            high = mid - 1
    return text[:low] + suffix
