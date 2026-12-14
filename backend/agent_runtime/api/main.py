"""FastAPI application entrypoint mounting `/api/v1/*`.

Pure Harness SDK default:
  - `AGENT_EXTENSIONS` defaults to empty (`""`) — zero RAG or Skills tables/routes mounted.
  - Zero built-in admin console; customers build/connect their own management systems.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import logging
import os
import time
from typing import Optional, Sequence

from fastapi import APIRouter, FastAPI, Request
import httpx

from agent_runtime import __version__ as SDK_VERSION
from agent_runtime.api import approvals, chat_stream, state, system, threads
from agent_runtime.framework.agent.app import AgentRuntimeApp, load_extension
from agent_runtime.framework.core.config import env_int, log_event
from agent_runtime.framework.core.protocols import AgentPlugin, StorageProtocol
from agent_runtime.framework.core.security import load_access_controller, load_identity_resolver
from agent_runtime.infra.llm.provider import OpenAICompatibleProvider
from agent_runtime.infra.pg.postgres import PgOssStore
from agent_runtime.infra.observability import ObservabilityHub

DEFAULT_EXTENSIONS = ""


def _load_configured_extensions() -> list[AgentPlugin]:
    raw = os.getenv("AGENT_EXTENSIONS", DEFAULT_EXTENSIONS).strip()
    if not raw or raw.lower() in ("none", "off"):
        return []
    return [load_extension(item.strip()) for item in raw.split(",") if item.strip()]


def _gc_interval_sec() -> int:
    return env_int("AGENT_GC_INTERVAL_SEC", 3600, min_value=0)


def _gc_batch_size() -> int:
    return env_int("AGENT_GC_BATCH_SIZE", 100, min_value=1)


async def _periodic_gc_loop(store, obs, *, interval_sec: int, batch_size: int) -> None:
    logger = logging.getLogger(__name__)
    while True:
        await asyncio.sleep(interval_sec)
        try:
            counts = await asyncio.to_thread(store.reclaim_expired_data, batch_size=batch_size)
            if any(counts.values()):
                log_event(obs, "gc_reclaimed", "system", "system", **counts)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Periodic data reclamation failed; will retry on next interval")


def create_app(
    *,
    store: Optional[StorageProtocol] = None,
    observability=None,
    extensions: Optional[Sequence[AgentPlugin]] = None,
) -> FastAPI:
    """Bootstrap the selected store. The caller owns any injected connection pool."""
    configured_extensions = list(extensions) if extensions is not None else _load_configured_extensions()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as resources:
            storage = store
            if storage is None:
                pg = PgOssStore(os.environ["PG_DSN"])
                await asyncio.to_thread(pg.open_pool)
                resources.push_async_callback(asyncio.to_thread, pg.close_pool)
                storage = pg
            await asyncio.to_thread(storage.bootstrap)

            client = await resources.enter_async_context(httpx.AsyncClient(follow_redirects=False))
            obs = (await resources.enter_async_context(observability(storage, client))
                   if observability else ObservabilityHub(storage))
            access_controller = load_access_controller()
            model = OpenAICompatibleProvider(client, obs, store=storage, access_controller=access_controller)
            runtime = AgentRuntimeApp(
                model=model,
                store=storage,
                obs=obs,
                extensions=configured_extensions,
                access_controller=access_controller,
            )
            await asyncio.to_thread(runtime.bootstrap_extensions)
            await asyncio.to_thread(runtime.run_service.reap_stale_runs, reason="startup_recovery")
            await runtime.recover_approval_handoffs()
            identity_resolver = load_identity_resolver(default_scope=runtime.default_identity())

            # The PG adapter checks both components. Other stores only promise aggregate health.
            app.state.storage_components = ("postgres", "file_store") if isinstance(storage, PgOssStore) else ()
            app.state.runtime = runtime
            app.state.identity_resolver = identity_resolver

            log_event(
                obs, "server_started",
                "system",
                "system",
                model=model.config.model,
                mode=model.config.effective,
                extensions=[e.name for e in configured_extensions],
            )
            gc_interval = _gc_interval_sec()
            gc_task = (
                asyncio.create_task(
                    _periodic_gc_loop(storage, obs, interval_sec=gc_interval, batch_size=_gc_batch_size())
                )
                if gc_interval > 0
                else None
            )
            try:
                yield
            finally:
                if gc_task is not None:
                    gc_task.cancel()
                    await asyncio.gather(gc_task, return_exceptions=True)
                await runtime.shutdown()

    app = FastAPI(
        title="Agent Runtime SDK API",
        version=SDK_VERSION,
        description=(
            "Agent Runtime 提供 HTTP 和 SSE 接口。"
            "任何自定义前端（React / Vue / 门户 / 小程序 / CLI）均可通过本接口独立接入。"
        ),
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def access_log_middleware(req: Request, call_next):
        t0 = time.monotonic()
        response = await call_next(req)
        path = req.url.path
        skip = ("/api/v1/health",)
        runtime = getattr(app.state, "runtime", None)
        obs = getattr(runtime, "obs", None) if runtime is not None else None
        if path not in skip and obs is not None:
            dur_ms = max(1, int((time.monotonic() - t0) * 1000))
            log_event(
                obs, "http_request",
                "http",
                req.query_params.get("thread_id", "-"),
                method=req.method,
                path=path,
                status_code=response.status_code,
                duration_ms=dur_ms,
            )
        return response

    v1_router = APIRouter()
    for sub in (system.router, threads.router, chat_stream.router, approvals.router, state.router):
        v1_router.include_router(sub)
    for ext in configured_extensions:
        for ext_router in ext.routers():
            v1_router.include_router(ext_router)

    app.include_router(v1_router, prefix="/api/v1")
    return app


app = create_app()
