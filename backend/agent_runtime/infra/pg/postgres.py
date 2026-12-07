"""Thin core `PgOssStore` facade composing PostgreSQL + local file kernel repositories.

Zero RAG, Skills, or Ops coupling — extensions own their own schemas and repositories.
"""

from __future__ import annotations

import os
from typing import Optional, TYPE_CHECKING

from agent_runtime.framework.core.storage import ObjectStoreProtocol, StorageProtocol
from agent_runtime.infra.files import LocalFileStore
from agent_runtime.infra.pg.approvals import PgApprovalsMixin
from agent_runtime.infra.pg.artifacts import PgArtifactsMixin
from agent_runtime.infra.pg.base import PgBase
from agent_runtime.infra.pg.gc import PgGcMixin
from agent_runtime.infra.pg.runs import PgRunsMixin
from agent_runtime.infra.pg.sessions import PgSessionsMixin

DEFAULT_PG_DSN = "postgresql://agent:agent_demo@localhost:5432/agent_runtime"


class PgOssStore(
    PgBase,
    PgSessionsMixin,
    PgRunsMixin,
    PgApprovalsMixin,
    PgArtifactsMixin,
    PgGcMixin,
):
    """Unified core PostgreSQL + pluggable ObjectStore facade implementing `StorageProtocol`."""

    def __init__(self, dsn: Optional[str] = None, oss: Optional[ObjectStoreProtocol] = None):
        super().__init__(dsn or os.getenv("PG_DSN") or DEFAULT_PG_DSN)
        self.oss: ObjectStoreProtocol = oss or LocalFileStore()

    def check_health(self) -> None:
        self.rows("SELECT 1")
        self.oss.check_available()


if TYPE_CHECKING:
    _check_pg_store: StorageProtocol = PgOssStore()
    _check_local_oss: ObjectStoreProtocol = LocalFileStore()


__all__ = ["PgOssStore"]
