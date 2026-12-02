"""Pluggable authentication (`IdentityResolver`) & minimal point authorization (`AccessController`)."""

from __future__ import annotations

from agent_runtime.framework.core.security.identity import (
    HeaderIdentityResolver,
    load_identity_resolver,
)
from agent_runtime.framework.core.security.models import (
    AccessControlError,
    AccessController,
    AccessDecision,
    AuthenticationError,
    AuthorizationError,
    IdentityResolver,
    ResourceRef,
    enforce_check,
    get_policy_rev,
    import_symbol,
    resolve_identity_async,
)
from agent_runtime.framework.core.security.rbac import (
    NoopAccessController,
    load_access_controller,
)

__all__ = [
    "AccessControlError",
    "AccessController",
    "AccessDecision",
    "AuthenticationError",
    "AuthorizationError",
    "HeaderIdentityResolver",
    "IdentityResolver",
    "NoopAccessController",
    "ResourceRef",
    "enforce_check",
    "get_policy_rev",
    "import_symbol",
    "load_access_controller",
    "load_identity_resolver",
    "resolve_identity_async",
]
