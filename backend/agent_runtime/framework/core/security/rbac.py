"""Minimal `AccessController` default implementation and environment loader.

The SDK ships zero built-in RBAC role rules (`admin`, `platform_admin`, etc.):
  - `NoopAccessController` (the default) opens all tool/artifact/model hooks while keeping
    creator-only approval protection (`owner_id == scope.user_id`) unless a customer supplies
    their own `AccessController` implementation.
"""

from __future__ import annotations

import os
from typing import Optional

from agent_runtime.framework.core.contracts import AuthScope
from agent_runtime.framework.core.security.models import (
    AccessController,
    AccessDecision,
    ResourceRef,
    import_symbol,
)


class NoopAccessController:
    """Default single-deployment controller: opens hooks, restricts approvals to thread owner."""

    def __init__(self, *, policy_rev: int = 1) -> None:
        self._policy_rev = policy_rev

    def check(self, scope: AuthScope, action: str, resource: ResourceRef) -> AccessDecision:
        if action == "approval:decide" and resource.owner_id and resource.owner_id != scope.user_id:
            return AccessDecision(
                False, "approval_not_authorized", code="not_found", policy_rev=self._policy_rev
            )
        return AccessDecision(True, policy_rev=self._policy_rev)

    def policy_rev(self, scope: AuthScope) -> int:
        return self._policy_rev


def load_access_controller(spec: Optional[str] = None) -> AccessController:
    """Load an `AccessController` from env/config: `default` | `noop` | `module:Symbol`."""
    raw = (spec if spec is not None else os.getenv("AGENT_ACCESS_CONTROLLER", "default")).strip()
    low = raw.lower()
    if not low or low in ("default", "noop"):
        return NoopAccessController()
    inst = import_symbol(raw)
    if not isinstance(inst, AccessController):
        raise TypeError(f"Loaded access controller '{raw}' does not implement AccessController protocol")
    return inst
