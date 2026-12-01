"""Shared FastAPI request identity & fail-closed point authorization helpers (async-first)."""

from __future__ import annotations

import inspect

from fastapi import HTTPException, Request

from agent_runtime.framework.core.contracts import AuthScope
from agent_runtime.framework.core.security import (
    AccessControlError,
    AccessDecision,
    AuthenticationError,
    AuthorizationError,
    HeaderIdentityResolver,
    ResourceRef,
    enforce_check,
)


def _get_resolver(req: Request):
    resolver = getattr(req.app.state, "identity_resolver", None)
    if resolver is not None:
        return resolver
    runtime = getattr(req.app.state, "runtime", None)
    default_scope = runtime.default_identity() if runtime is not None else None
    return HeaderIdentityResolver(default_scope=default_scope, trust_headers=True)


async def caller_scope_async(req: Request) -> AuthScope:
    """Resolve caller identity asynchronously (supports both sync and async IdentityResolver)."""
    resolver = _get_resolver(req)
    try:
        resolved = resolver.resolve(req)
        if inspect.isawaitable(resolved):
            resolved = await resolved
        if not isinstance(resolved, AuthScope):
            raise AuthenticationError("invalid_resolved_identity")
        return resolved
    except AuthenticationError as exc:
        raise HTTPException(401, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(401, f"identity_resolver_error:{type(exc).__name__}") from exc


async def require_access_async(
    req: Request,
    scope: AuthScope,
    action: str,
    resource: ResourceRef,
) -> AccessDecision:
    """Fail-closed authorization gate supporting both sync and async AccessController."""
    ac = req.app.state.runtime.access_controller
    try:
        return await enforce_check(ac, scope, action, resource)
    except AuthorizationError as exc:
        raise HTTPException(exc.status_code, exc.reason) from exc
    except AccessControlError as exc:
        raise HTTPException(503, str(exc)) from exc
