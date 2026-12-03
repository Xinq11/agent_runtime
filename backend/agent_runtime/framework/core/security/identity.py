"""Minimal `IdentityResolver` default implementation and environment loader.

The SDK ships zero built-in role hierarchies or gateway signature schemes:
  - By default, resolves `X-User-Id` if supplied (plus optional pass-through `X-User-Roles`
    solely for customer plugins), falling back to `AuthScope("default")`.
  - Secondary developers plug in their own SSO / JWT / gateway verification by implementing
    `IdentityResolver` and configuring `AGENT_IDENTITY_RESOLVER=module.path:Symbol`.
"""

from __future__ import annotations

from dataclasses import replace
import os
from typing import Any, Optional

from agent_runtime.framework.core.contracts import AuthScope
from agent_runtime.framework.core.security.models import (
    AuthenticationError,
    IdentityResolver,
    import_symbol,
)


class HeaderIdentityResolver:
    """Default lightweight resolver: reads optional `X-User-Id` or falls back to `default_scope`."""

    def __init__(self, *, default_scope: Optional[AuthScope] = None) -> None:
        self._default_scope = default_scope or AuthScope("default")

    def resolve(self, context: Any) -> AuthScope:
        headers = getattr(context, "headers", context) if context is not None else {}
        if not headers or "X-User-Id" not in headers:
            return self._default_scope
        raw_user = str(headers["X-User-Id"])
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_user) or not raw_user.strip():
            raise AuthenticationError("invalid_user_id")
        raw_roles = headers.get("X-User-Roles")
        roles = (
            tuple(r.strip() for r in str(raw_roles).split(",") if r.strip())
            if raw_roles is not None
            else self._default_scope.roles
        )
        return replace(self._default_scope, user_id=raw_user.strip(), roles=roles)


def load_identity_resolver(
    spec: Optional[str] = None,
    *,
    default_scope: Optional[AuthScope] = None,
) -> IdentityResolver:
    """Load an `IdentityResolver` from env/config: `default` | `header` | `module:Symbol`."""
    raw = (spec if spec is not None else os.getenv("AGENT_IDENTITY_RESOLVER", "default")).strip()
    low = raw.lower()
    if not low or low in ("default", "header"):
        return HeaderIdentityResolver(default_scope=default_scope)
    inst = import_symbol(raw)
    if not isinstance(inst, IdentityResolver):
        raise TypeError(f"Loaded identity resolver '{raw}' does not implement IdentityResolver protocol")
    return inst
