"""Shared FastAPI request identity & fail-closed point authorization helpers (async-first)."""

from __future__ import annotations

from contextlib import contextmanager

from fastapi import HTTPException, Request

from agent_runtime.framework.core.capacity import CapacityExceeded
from agent_runtime.framework.core.contracts import AuthScope
from agent_runtime.framework.core.security import (
    AccessControlError,
    AccessDecision,
    AuthenticationError,
    AuthorizationError,
    HeaderIdentityResolver,
    ResourceRef,
    enforce_check,
    resolve_identity_async,
)
from agent_runtime.framework.core.security.models import readable_workspace_paths


def _get_resolver(req: Request):
    resolver = getattr(req.app.state, "identity_resolver", None)
    if resolver is not None:
        return resolver
    runtime = getattr(req.app.state, "runtime", None)
    default_scope = runtime.default_identity() if runtime is not None else None
    return HeaderIdentityResolver(default_scope=default_scope)


async def caller_scope_async(req: Request) -> AuthScope:
    """Resolve caller identity asynchronously (supports both sync and async IdentityResolver)."""
    # 从req中提取身份信息
    resolver = _get_resolver(req)
    try:
        # 获取具体的AuthScope
        return await resolve_identity_async(resolver, req)
    except AuthenticationError as exc:
        raise HTTPException(401, str(exc)) from exc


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


async def visible_files(req, scope, thread_id, files):
    """Filter public workspace rows using the same resource as a direct read."""
    try:
        paths = await readable_workspace_paths(
            req.app.state.runtime.access_controller, scope, thread_id, (f["logical_path"] for f in files)
        )
    except AccessControlError as exc:
        raise HTTPException(503, str(exc)) from exc
    return [f for f in files if f["logical_path"] in paths]


@contextmanager
def capacity_response():
    try:
        yield
    except CapacityExceeded as exc:
        raise HTTPException(503, str(exc), headers={"Retry-After": "1"}) from exc
