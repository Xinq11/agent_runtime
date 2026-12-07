"""Unified `AgentRuntimeApp` SDK assembler — core kernel + pluggable providers/plugins + frozen registry."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, List, Optional, Sequence

from agent_runtime.framework.agent.approvals import ApprovalHandoffMixin
from agent_runtime.framework.agent.runner import RunLifecycleMixin
from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.core.capacity import WorkCapacity
from agent_runtime.framework.core.config import call_sync_or_async
from agent_runtime.framework.core.contracts import AuthScope, SSEEvent
from agent_runtime.framework.core.middleware import MiddlewareChain
from agent_runtime.framework.core.protocols import (
    AgentMiddleware,
    AgentPlugin,
    AppMetadata,
    RagProvider,
    SkillProvider,
    StorageProtocol,
)
from agent_runtime.framework.core.runs import RunService
from agent_runtime.framework.core.security import (
    AccessController,
    NoopAccessController,
    import_symbol,
)
from agent_runtime.framework.core.sse import RunEventBroker
from agent_runtime.framework.core.workflow import DEFAULT_SYSTEM_PROMPT, AgentTurnExecutor
from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
from agent_runtime.framework.tools.gateway import ToolGateway
from agent_runtime.framework.tools.rag import register_rag_tool
from agent_runtime.framework.tools.registry import ToolRegistry, ToolSpec
from agent_runtime.framework.tools.skills import SkillCatalogMiddleware, register_skill_tools
from agent_runtime.framework.tools.subagent import SubAgentProfile, register_subagent_tool


def load_extension(spec: str) -> AgentPlugin:
    """Dynamically load a customer plugin by `module.path:Symbol`."""
    return import_symbol(spec)


class AgentRuntimeApp(RunLifecycleMixin, ApprovalHandoffMixin):
    """Unified runtime container backing both Python SDK and FastAPI HTTP/SSE server."""

    def __init__(
        self,
        *,
        model: Optional[Any] = None,
        store: Optional[StorageProtocol] = None,
        obs: Optional[Any] = None,
        extensions: Sequence[AgentPlugin] = (),
        tools: Sequence[ToolSpec] = (),
        subagents: Sequence[SubAgentProfile] = (),
        skill_provider: Optional[SkillProvider] = None,
        rag_provider: Optional[RagProvider] = None,
        document_parser=None,
        rag_top_k: int = 4,
        skill_inline_limit: int = 20,
        skill_max_inline_chars: int = 1600,
        middlewares: Sequence[AgentMiddleware] = (),
        system_prompt: Optional[str] = None,
        budget: Optional[ContextBudget] = None,
        max_result_tokens: int = 450,
        loop_limit: int = 3,
        max_steps: Optional[int] = None,
        max_tokens_per_run: Optional[int] = None,
        emit_tool_events: bool = True,
        on_event: Optional[Any] = None,
        access_controller: Optional[AccessController] = None,
    ) -> None:
        if store is None:
            from agent_runtime.infra.pg.postgres import PgOssStore

            store = PgOssStore()
        if obs is None:
            from agent_runtime.infra.observability import ObservabilityHub

            obs = ObservabilityHub(store)
        if model is None:
            from agent_runtime.infra.llm.provider import OpenAICompatibleProvider

            model = OpenAICompatibleProvider(None, obs, store=store, access_controller=access_controller)

        self.store = store
        self.obs = obs
        self.model = model
        self.access_controller: AccessController = (
            access_controller if access_controller is not None else NoopAccessController()
        )
        self.run_capacity = WorkCapacity("AGENT_MAX_CONCURRENT_RUNS", 8, "运行名额")
        self.upload_capacity = WorkCapacity("AGENT_MAX_CONCURRENT_UPLOADS", 2, "附件处理名额")
        self.run_service = RunService(self.store, obs=self.obs)
        self._stopping = False
        self._approval_owners: set[asyncio.Task] = set()
        self.sse_broker = RunEventBroker()
        if budget is not None:
            self.budget = budget
        else:
            model_name = getattr(getattr(self.model, "config", None), "model", "")
            self.budget = ContextBudget.for_model(model_name) if model_name else ContextBudget()
        self.max_steps = (
            max(1, int(max_steps))
            if max_steps is not None
            else max(1, int(os.getenv("AGENT_MAX_STEPS", "15")))
        )
        self.max_tokens_per_run = (
            max(0, int(max_tokens_per_run))
            if max_tokens_per_run is not None
            else max(0, int(os.getenv("AGENT_MAX_TOKENS_PER_RUN", "200000")))
        )

        seen_names: set[str] = set()
        for ext in extensions:
            if ext.name in seen_names:
                raise ValueError(f"Duplicate extension name registered: '{ext.name}'")
            seen_names.add(ext.name)
        self.extensions: List[AgentPlugin] = list(extensions)

        parsers = [p for p in (document_parser, *(e.document_parser() for e in extensions)) if p is not None]
        if len(parsers) > 1:
            raise ValueError("Multiple document parsers configured")
        self.document_parser = next(iter(parsers), None)

        skill_providers = [p for p in (skill_provider, *(e.skill_provider() for e in self.extensions)) if p is not None]
        if len(skill_providers) > 1:
            raise ValueError("Multiple SkillProvider instances configured; supply at most one")
        self.skill_provider: Optional[SkillProvider] = skill_providers[0] if skill_providers else None

        rag_providers = [p for p in (rag_provider, *(e.rag_provider() for e in self.extensions)) if p is not None]
        if len(rag_providers) > 1:
            raise ValueError("Multiple RagProvider instances configured; supply at most one")
        self.rag_provider: Optional[RagProvider] = rag_providers[0] if rag_providers else None

        self.middlewares = MiddlewareChain(middlewares)
        if self.skill_provider is not None:
            self.middlewares.add(
                SkillCatalogMiddleware(
                    self.skill_provider,
                    access_controller=self.access_controller,
                    inline_limit=skill_inline_limit,
                    max_inline_chars=skill_max_inline_chars,
                )
            )
        for ext in self.extensions:
            for mw in ext.middlewares():
                self.middlewares.add(mw)

        self.registry = ToolRegistry()
        register_immutable_builtin_tools(
            self.registry, self.store, access_controller=self.access_controller
        )

        self.gateway = ToolGateway(
            store=self.store,
            registry=self.registry,
            tracer=self.obs,
            max_result_tokens=max_result_tokens,
            loop_limit=loop_limit,
            middlewares=self.middlewares,
            access_controller=self.access_controller,
            emit_events=emit_tool_events,
        )

        if self.skill_provider is not None:
            register_skill_tools(self.registry, self.skill_provider, inline_limit=skill_inline_limit)
        if self.rag_provider is not None:
            register_rag_tool(self.registry, self.rag_provider, top_k=rag_top_k)

        for spec in tools:
            self.registry.register(spec)
        for profile in subagents:
            self._wire_subagent(profile)
        for ext in self.extensions:
            ext.register_tools(
                registry=self.registry,
                store=self.store,
                model=self.model,
                gateway=self.gateway,
                obs=self.obs,
            )
            for profile in ext.subagents():
                self._wire_subagent(profile)
        self.registry.freeze()

        metas = [m for ext in self.extensions if (m := ext.metadata()) is not None]
        if len(metas) > 1:
            names = [m.plugin_name for m in metas]
            raise ValueError(
                f"Multiple extensions define AppMetadata: {names}; only one primary customer extension may set UI branding"
            )
        self._metadata = metas[0] if metas else AppMetadata()

        identities = [i for ext in self.extensions if (i := ext.default_identity()) is not None]
        self._default_identity = identities[-1] if identities else AuthScope("default")

        if system_prompt is not None:
            self.system_prompt = system_prompt
        else:
            parts = [ext.system_prompt.strip() for ext in self.extensions if ext.system_prompt.strip()]
            self.system_prompt = "\n\n".join(parts) if parts else DEFAULT_SYSTEM_PROMPT

        async def _dispatch_event(event: SSEEvent, *, request_listener=None) -> None:
            self.sse_broker.publish(event)
            listeners = (on_event,) if on_event == request_listener else (on_event, request_listener)
            for listener in listeners:
                if listener is None:
                    continue
                try:
                    await call_sync_or_async(listener, event)
                except Exception:
                    logging.getLogger(__name__).exception("Event listener failed for %s", event.event)

        self._dispatch_event = _dispatch_event
        self.compactor = SessionCompactor(self.store, self.model, self.budget, obs=self.obs)
        self.execute_loop = AgentTurnExecutor(
            store=self.store,
            obs=self.obs,
            model=self.model,
            gateway=self.gateway,
            system_prompt=self.system_prompt,
            middlewares=self.middlewares,
            budget=self.budget,
            compactor=self.compactor,
            max_steps=self.max_steps,
            access_controller=self.access_controller,
        )

    def _wire_subagent(self, profile: SubAgentProfile) -> None:
        register_subagent_tool(
            registry=self.registry,
            profile=profile,
            model_client=self.model,
            tool_gateway=self.gateway,
            obs=self.obs,
            budget=self.budget,
        )

    def bootstrap_extensions(self) -> None:
        """Invoke idempotent plugin bootstrap hooks (customer tables, seeds, etc.)."""
        for ext in self.extensions:
            ext.bootstrap_store(self.store)

    def metadata(self) -> AppMetadata:
        return self._metadata

    def default_identity(self) -> AuthScope:
        return self._default_identity

    async def shutdown(self) -> None:
        self._stopping = True
        await self.run_service.shutdown()
        if self._approval_owners:
            await asyncio.gather(*self._approval_owners, return_exceptions=True)
        await self.gateway.sync_calls.drain()
        await self.compactor.drain()
