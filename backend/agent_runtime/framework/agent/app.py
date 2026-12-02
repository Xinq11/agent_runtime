"""Unified `AgentRuntimeApp` SDK assembler — core kernel + pluggable providers/plugins + frozen registry."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
import hashlib
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from uuid import NAMESPACE_URL, uuid5

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.core.config import ModelSettings, call_sync_or_async, uid
from agent_runtime.framework.core.contracts import (
    ApprovalDecision,
    AuthScope,
    ExecutionContext,
    RunRecord,
    SSEEvent,
)
from agent_runtime.framework.core.middleware import MiddlewareChain
from agent_runtime.framework.core.protocols import (
    AgentMiddleware,
    AgentPlugin,
    AppMetadata,
    RagProvider,
    SkillProvider,
)
from agent_runtime.framework.core.runs import RunAlreadyStarted, RunNotFoundError, RunService, RunStateError
from agent_runtime.framework.core.sse import RunEventBroker
from agent_runtime.framework.core.security import (
    AccessController,
    NoopAccessController,
    ResourceRef,
    enforce_check,
    import_symbol,
)
from agent_runtime.framework.core.workflow import (
    DEFAULT_SYSTEM_PROMPT,
    build_agent_graph,
    extract_interrupt_tickets,
    graph_config,
    invoke_phase,
    pending_tickets,
)
from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
from agent_runtime.framework.tools.gateway import ToolGateway
from agent_runtime.framework.tools.rag import RagAutoInjectMiddleware, register_rag_tool
from agent_runtime.framework.tools.registry import ToolRegistry, ToolSpec
from agent_runtime.framework.tools.skills import SkillCatalogMiddleware, register_skill_tools
from agent_runtime.framework.tools.subagent import SubAgentProfile, register_subagent_tool


def load_extension(spec: str) -> AgentPlugin:
    """Dynamically load a customer plugin by `module.path:Symbol`."""
    return import_symbol(spec)


class AgentRuntimeApp:
    """Unified runtime container backing both Python SDK and FastAPI HTTP/SSE server."""

    def __init__(
        self,
        *,
        model: Optional[Any] = None,
        store: Optional[Any] = None,
        obs: Optional[Any] = None,
        checkpointer: Optional[Any] = None,
        extensions: Sequence[AgentPlugin] = (),
        tools: Sequence[ToolSpec] = (),
        subagents: Sequence[SubAgentProfile] = (),
        skill_provider: Optional[SkillProvider] = None,
        rag_provider: Optional[RagProvider] = None,
        rag_mode: str = "tool",  # "tool" | "auto_inject" | "both"
        rag_top_k: int = 4,
        skill_inline_limit: int = 20,
        skill_max_inline_chars: int = 1600,
        middlewares: Sequence[AgentMiddleware] = (),
        system_prompt: Optional[str] = None,
        budget: Optional[ContextBudget] = None,
        max_result_tokens: int = 450,
        loop_limit: int = 3,
        max_steps: Optional[int] = None,
        emit_tool_events: bool = True,
        on_event: Optional[Any] = None,
        access_controller: Optional[AccessController] = None,
    ) -> None:
        if rag_mode not in ("tool", "auto_inject", "both"):
            raise ValueError(f"Invalid rag_mode '{rag_mode}'; expected 'tool' | 'auto_inject' | 'both'")
        if store is None:
            from agent_runtime.infra.pg.postgres import PgOssStore

            store = PgOssStore()
        if obs is None:
            from agent_runtime.infra.plg.hub import ObservabilityHub

            obs = ObservabilityHub(store)
        if model is None:
            from agent_runtime.infra.llm.provider import OpenAICompatibleProvider

            model = OpenAICompatibleProvider(None, obs)

        self.store = store
        self.obs = obs
        self.model = model
        self.checkpointer = checkpointer if checkpointer is not None else InMemorySaver()
        self.access_controller: AccessController = (
            access_controller if access_controller is not None else NoopAccessController()
        )
        self.run_service = RunService(self.store, obs=self.obs)
        self.sse_broker = RunEventBroker()
        self._custom_budget = budget is not None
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

        seen_names: set[str] = set()
        for ext in extensions:
            if ext.name in seen_names:
                raise ValueError(f"Duplicate extension name registered: '{ext.name}'")
            seen_names.add(ext.name)
        self.extensions: List[AgentPlugin] = list(extensions)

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
        if self.rag_provider is not None and rag_mode in ("auto_inject", "both"):
            self.middlewares.add(
                RagAutoInjectMiddleware(
                    self.rag_provider,
                    access_controller=self.access_controller,
                    top_k=rag_top_k,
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
        if self.rag_provider is not None and rag_mode in ("tool", "both"):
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

        async def _dispatch_event(event: SSEEvent) -> None:
            self.sse_broker.publish(event)
            if on_event is not None:
                await call_sync_or_async(on_event, event)

        self.compactor = SessionCompactor(self.store, self.model, self.budget, obs=self.obs)
        self.graph = build_agent_graph(
            store=self.store,
            obs=self.obs,
            model=self.model,
            gateway=self.gateway,
            checkpointer=self.checkpointer,
            system_prompt=self.system_prompt,
            middlewares=self.middlewares,
            budget=self.budget,
            compactor=self.compactor,
            max_steps=self.max_steps,
            on_event=_dispatch_event,
            cancel_checker=self.run_service.is_cancelled,
            access_controller=self.access_controller,
        )

    def _wire_subagent(self, profile: SubAgentProfile) -> None:
        register_subagent_tool(
            registry=self.registry,
            profile=profile,
            model_client=self.model,
            tool_gateway=self.gateway,
            obs=self.obs,
            tool_spec_cls=ToolSpec,
            budget=self.budget,
        )

    def get_extension(self, name: str) -> Optional[AgentPlugin]:
        return next((e for e in self.extensions if e.name == name), None)

    def extension_routers(self) -> List[Any]:
        out: List[Any] = []
        for ext in self.extensions:
            out.extend(ext.routers())
        return out

    def bootstrap_extensions(self) -> None:
        """Invoke idempotent plugin bootstrap hooks (customer tables, seeds, etc.)."""
        for ext in self.extensions:
            ext.bootstrap_store(self.store)

    def metadata(self) -> AppMetadata:
        return self._metadata

    def default_identity(self) -> AuthScope:
        return self._default_identity

    def update_model_config(self, cfg: ModelSettings) -> ModelSettings:
        """Hot-update active model config and synchronize auto-resolved ContextBudget."""
        self.model.config = cfg
        if not self._custom_budget and cfg.model:
            self.budget = ContextBudget.for_model(cfg.model)
            self.compactor.budget = self.budget
        return cfg

    async def prepare_turn_run(
        self,
        user_text: str,
        *,
        ctx: Optional[ExecutionContext] = None,
        thread_id: Optional[str] = None,
        scope: Optional[AuthScope] = None,
        request_id: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Tuple[ExecutionContext, RunRecord]:
        """Unified thread-ownership verification + Run creation shared by SDK and HTTP."""
        if ctx is not None and request_id is not None and request_id != ctx.request_id:
            raise ValueError("request_id 与 ctx.request_id 不一致")
        if ctx is None:
            scope = scope or self.default_identity()
            if not thread_id and request_id:
                # A retry of the first turn may not yet know the server-assigned thread ID.
                key = f"agent-runtime:first-turn:{len(scope.user_id)}:{scope.user_id}:{request_id}"
                thread_id = f"th_{uuid5(NAMESPACE_URL, key).hex}"
            ctx = ExecutionContext(
                trace_id=trace_id or uid("tr"),
                thread_id=thread_id or uid("th"),
                request_id=request_id or uid("req"),
                auth_scope=scope,
            )
        await asyncio.to_thread(
            self.store.create_thread,
            ctx.auth_scope,
            ctx.thread_id,
            "新对话",
        )
        admission = asyncio.create_task(asyncio.to_thread(
            self.run_service.start_run,
            scope=ctx.auth_scope,
            thread_id=ctx.thread_id,
            trace_id=ctx.trace_id,
            request_id=ctx.request_id,
            run_id=ctx.run_id or None,
            request_hash=hashlib.sha256(user_text.encode("utf-8")).hexdigest(),
        ))
        try:
            run = await asyncio.shield(admission)
        except asyncio.CancelledError:
            # The PG transaction may still acquire its row after the HTTP caller leaves.
            # Only this submission's new reservation can be abandoned; never cancel a replay.
            try:
                abandoned = await admission
            except Exception:
                pass
            else:
                await asyncio.to_thread(self.run_service.mark_finished, abandoned.run_id, status="cancelled")
            raise
        ctx.run_id = run.run_id
        return ctx, run

    async def execute_run_state(
        self,
        *,
        run_id: str,
        scope: AuthScope,
        thread_id: str,
        trace_id: str,
        request_id: str,
        start_ms: Optional[int] = None,
        user_text: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Single graph execution path shared by both Python SDK and FastAPI SSE."""
        t0 = start_ms if start_ms is not None else int(time.time() * 1000)
        state = {
            "run_id": run_id,
            "thread_id": thread_id,
            "trace_id": trace_id,
            "request_id": request_id,
            "scope": asdict(scope),
            "messages": [],
            "persisted_count": 0,
            "step": 0,
            "counts": {},
            "start_ms": t0,
        }
        return await self._run_phase(run_id, state, graph_config(run_id, max_steps=self.max_steps),
                                     trace_id, t0, user_text=user_text)

    async def _run_phase(self, run_id, payload, cfg, trace_id, start_ms, *, user_text=None,
                         review_id=None, checkpoint_result=None):
        """Own the task and lease until graph output and its durable status are recorded."""
        service = self.run_service
        if run_id:
            service.attach_task(run_id, asyncio.current_task())
        cancelled = {"run_id": run_id, "status": "cancelled", "final_answer": ""}
        try:
            if run_id:
                rec = await asyncio.to_thread(service.get_run_by_id, run_id)
                if rec.status == "cancelled":
                    return cancelled
                if rec.status != "running":
                    raise RunStateError(f"运行当前状态为 {rec.status}")
            try:
                if user_text is not None:
                    await asyncio.to_thread(self.store.record_turn_start, payload["thread_id"], trace_id, user_text)
                result = checkpoint_result
                if result is None:
                    result = await invoke_phase(
                        self.graph,
                        self.store,
                        payload,
                        cfg,
                        trace_id,
                        start_ms,
                        obs=self.obs,
                        is_resume=bool(review_id),
                    )
            except Exception as exc:
                if run_id:
                    rec = await asyncio.to_thread(service.get_run_by_id, run_id)
                    if rec.status == "cancelled":
                        return cancelled
                    if review_id:
                        abort_err = getattr(self.store, "abort_approval_resume_on_error", None)
                        if abort_err is not None:
                            still_pending = False
                            try:
                                snap = await self.graph.aget_state(cfg)
                                still_pending = any(
                                    t.get("review_id") == review_id for t in pending_tickets(snap)
                                )
                            except Exception:
                                pass
                            await asyncio.to_thread(
                                abort_err,
                                run_id,
                                review_id,
                                still_pending=still_pending,
                                error_detail=type(exc).__name__,
                            )
                        raise
                    await asyncio.to_thread(service.mark_finished, run_id, status="failed",
                                            error_detail=type(exc).__name__)
                raise

            tickets = extract_interrupt_tickets(result.get("__interrupt__", []))
            if tickets:
                result["__interrupt__"] = tickets
            if run_id:
                status = "paused" if tickets else "completed"
                if review_id:
                    receipt = {"run_id": run_id, "trace_id": trace_id, "status": status,
                               "final_answer": result.get("final_answer", "")}
                    if tickets:
                        receipt["__interrupt__"] = tickets
                    transition = await asyncio.to_thread(
                        self.store.finish_approval_resume, run_id, review_id, receipt)
                elif tickets:
                    transition = await asyncio.to_thread(service.mark_paused, run_id)
                else:
                    transition = await asyncio.to_thread(service.mark_finished, run_id, status=status)
                if transition is None:
                    if (await asyncio.to_thread(service.get_run_by_id, run_id)).status == "cancelled":
                        return cancelled
                    raise RunStateError("运行状态已变更")
                result.update(run_id=run_id, status=status)
            return result
        except asyncio.CancelledError:
            if run_id and review_id:
                rec = await asyncio.to_thread(service.get_run_by_id, run_id)
                if rec.status != "cancelled":
                    # A disconnected approval caller leaves a durable intent for retry.
                    raise
            elif run_id:
                await asyncio.to_thread(service.mark_finished, run_id, status="cancelled")
            return cancelled
        finally:
            if run_id:
                service.detach_task(run_id, asyncio.current_task())

    async def run_turn(
        self,
        user_text: str,
        *,
        ctx: Optional[ExecutionContext] = None,
        thread_id: Optional[str] = None,
        scope: Optional[AuthScope] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a new turn, or return the original run receipt on a keyed retry."""
        try:
            ctx, run = await self.prepare_turn_run(
                user_text, ctx=ctx, thread_id=thread_id, scope=scope, request_id=request_id,
            )
        except RunAlreadyStarted as replay:
            return replay.receipt()
        return await self.execute_run_state(
            run_id=run.run_id, scope=ctx.auth_scope, thread_id=ctx.thread_id,
            trace_id=ctx.trace_id, request_id=ctx.request_id, user_text=user_text,
        )

    async def abort_run(
        self,
        *,
        scope: Optional[AuthScope] = None,
        run_id: Optional[str] = None,
        thread_id: Optional[str] = None,
    ):
        return await asyncio.to_thread(
            self.run_service.request_abort,
            scope=scope or self.default_identity(),
            run_id=run_id,
            thread_id=thread_id,
        )

    async def resume_approval(
        self,
        *,
        thread_id: str,
        decision: ApprovalDecision,
        scope: Optional[AuthScope] = None,
    ) -> Dict[str, Any]:
        """Single unified approval-resume path for both Python SDK and HTTP API."""
        caller = scope or self.default_identity()
        ticket = await asyncio.to_thread(self.store.get_approval_ticket, decision.review_id)
        if ticket is None or ticket.thread_id != thread_id:
            raise RunNotFoundError("审批单不存在")

        await enforce_check(
            self.access_controller,
            caller,
            "approval:decide",
            ResourceRef(
                kind="approval",
                id=decision.review_id,
                owner_id=ticket.actor_id,
                attrs={
                    "tool_name": ticket.tool_name,
                    "thread_id": thread_id,
                },
            ),
        )

        decision = replace(decision, approver_id=caller.user_id)
        return await self._resume_ticket(ticket, decision)

    async def _resume_ticket(self, ticket, decision):
        cfg = graph_config(ticket.run_id or ticket.thread_id, max_steps=self.max_steps)
        async with self.store.approval_executor(ticket.run_id or ticket.thread_id):
            snapshot = await self.graph.aget_state(cfg)
            values = getattr(snapshot, "values", {}) or {}
            pending = pending_tickets(snapshot)
            matched = any(t["review_id"] == decision.review_id for t in pending)
            run_id = ticket.run_id or values.get("run_id")
            if run_id:
                receipt = await asyncio.to_thread(
                    self.store.begin_approval_resume, run_id, decision, checkpoint_pending=matched)
                if receipt is not None:
                    return receipt
            elif matched:
                # Legacy thread-keyed checkpoints created before durable runs.
                await asyncio.to_thread(self.store.record_approval_decision, decision)
            else:
                raise RunStateError("审批单未处于暂停状态")
            if not values or (run_id and values.get("run_id") != run_id):
                raise RunStateError("找不到匹配的运行检查点")

            payload = Command(resume=decision.review_id) if matched else None
            result = None
            if not matched and (pending or not snapshot.next):
                # Crash after the graph advanced: acknowledge its next interrupt or terminal answer.
                result = dict(values)
                if pending:
                    result["__interrupt__"] = pending
            return await self._run_phase(run_id, payload, cfg, values["trace_id"], values["start_ms"],
                                         review_id=decision.review_id, checkpoint_result=result)

    async def recover_approval_resumes(self):
        """Finish previously authorized intents after API startup; other live executors keep ownership."""
        for row in await asyncio.to_thread(self.store.pending_approval_resumes):
            ticket = await asyncio.to_thread(self.store.get_approval_ticket, row["review_id"])
            if ticket is None:
                continue
            decision = ApprovalDecision(ticket.review_id, row["decision"] == "approved", row["approver_id"])
            try:
                await self._resume_ticket(ticket, decision)
            except Exception as exc:
                self.obs.log_event("approval_recovery_deferred", ticket.run_id, ticket.thread_id,
                                   review_id=ticket.review_id, error=type(exc).__name__)
