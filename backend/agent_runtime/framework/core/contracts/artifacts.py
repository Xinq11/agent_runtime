"""Core storage artifact and versioned workspace file records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class ToolOutputBlob:
    ref_id: str
    resource_owner: str
    tool_name: str
    preview: str
    total_chars: int
    expires_at: float
    oss_key: Optional[str] = None


@dataclass
class WorkspaceFileRecord:
    """Local workspace file with PostgreSQL version and owner metadata."""

    thread_id: str
    logical_path: str
    version: int
    oss_key: str
    sha256: str
    size_bytes: int
    content_type: str = "text/plain; charset=utf-8"
    updated_by: str = ""
    extracted_oss_key: Optional[str] = None
    extracted_chars: int = 0


    def public(self) -> dict:
        return {name: getattr(self, name) for name in (
            "logical_path", "version", "sha256", "size_bytes",
            "content_type", "extracted_chars", "updated_by",
        )}


MAX_FILES_PER_THREAD = 50
