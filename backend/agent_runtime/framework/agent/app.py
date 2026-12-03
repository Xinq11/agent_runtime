"""Unified `AgentRuntimeApp` SDK assembler — core kernel + pluggable providers/plugins + frozen registry."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from functools import partial
import logging
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from uuid import NAMESPACE_URL, uuid5


from agent_runtime.framework.context.compaction import SessionCompactor
from agent_runtime.framework.context.memory import ContextBudget
from agent_runtime.framework.core.capacity import CapacityExceeded, WorkCapacity
from agent_runtime.framework.core.config import call_sync_or_async, uid
from agent_runtime.framework.core.contracts.messages import AttachmentVersionUnavailable
from agent_runtime.framework.core.contracts import (
    ApprovalDecision,
    ApprovalTicket,
    AuthScope,
    WriteReconciliationRequired,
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
from agent_runtime.framework.core.runs import RunNotFoundError, RunService, RunStateError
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
    build_agent_loop,
    trace_phase,
)
from agent_runtime.framework.tools.builtins import register_immutable_builtin_tools
from agent_runtime.framework.tools.gateway import ToolGateway
from agent_runtime.framework.tools.rag import register_rag_tool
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
        self.execute_loop = build_agent_loop(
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
            model_name=ctx.model_name,
            depth=ctx.depth,
            max_depth=ctx.max_depth,
        ))
        try:
            run = await asyncio.shield(admission)
        except asyncio.CancelledError:
            # The PG transaction may still acquire its row after the HTTP caller leaves.
            try:
                abandoned = await admission
            except Exception:
                pass
            else:
                await asyncio.to_thread(self.run_service.mark_finished, abandoned.run_id, status="cancelled")
            raise
        ctx.run_id = run.run_id
        return ctx, run

    # 聊天请求和审批恢复共用这个入口，这个方法负责跟踪当前任务，直到本阶段的执行结果和 Run 状态处理完毕。
    async def execute_run_state(self, request_ctx, *, user_text=None, review_id=None, start_ms=None):
        # 服务开始关闭时，先处理已经登记的 Run。
        if self._stopping:
            # 有 review_id 表示这次请求要接着执行一个审批已处理的 Run。
            if review_id:
                # 把这次恢复对应的 Run 交回存储层，在工作线程里更新状态。
                await asyncio.to_thread(self.store.finish_approval_resume, request_ctx.run_id, review_id, "paused", review_id)
            # 普通聊天请求在关停时走取消分支。
            else:
                # 尝试把已登记、仍在运行的 Run 标记为 cancelled。
                await asyncio.to_thread(self.run_service.mark_finished, request_ctx.run_id, status="cancelled")
            # 通知上层当前服务无法接单，执行流程到此结束。
            raise CapacityExceeded("服务正在关闭")
        # 后续通过同一个 RunService 查询状态、登记任务和写入结果。
        service = self.run_service
        # run_id 用来定位运行记录，trace_id 用来关联本轮的消息和追踪记录。
        run_id, trace_id = request_ctx.run_id, request_ctx.trace_id
        # 沿用调用方给的起始时间，缺省时取当前 Unix 时间戳，单位为毫秒。
        start_ms = start_ms if start_ms is not None else int(time.time() * 1000)
        # 复制请求上下文，给新上下文接上事件分发器，同时保留请求自己的监听器。
        ctx = replace(request_ctx, on_event=partial(self._dispatch_event, request_listener=request_ctx.on_event),
                      # 循环每次检查取消时，会先查请求方的信号，再查这个 Run 的取消状态。
                      is_cancelled=lambda: request_ctx.check_cancelled() or bool(run_id and service.is_cancelled(run_id)),
                      # 沿用已有的父追踪节点，缺省时把本阶段挂到当前 trace 的根节点。
                      parent_span_id=request_ctx.parent_span_id or f"{trace_id}_root")
        # 有 run_id 才把当前任务纳入 RunService 跟踪。
        if run_id:
            # 把正在执行本方法的 asyncio 任务关联到 run_id，供取消和心跳管理使用。
            service.attach_task(run_id, asyncio.current_task())
        # 统一取消时的返回格式，调用方可以据此发送 cancelled 事件。
        cancelled = {"run_id": run_id, "status": "cancelled", "final_answer": ""}
        # 从这里开始，所有返回和异常都会经过末尾的 finally 清理。
        try:
            # 有运行记录时，先从存储读取最新状态。
            if run_id:
                # 在线程里执行同步查询，等待结果时让出事件循环。
                rec = await asyncio.to_thread(service.get_run_by_id, run_id)
                # 使用运行记录里的模型名，让执行上下文与已登记的 Run 一致。
                ctx.model_name = rec.model_name
                # 恢复当前子 Agent 深度和允许的最大深度，供后续委派时判断。
                ctx.depth, ctx.max_depth = rec.depth, rec.max_depth
                # 如果取消操作已先一步写入数据库，就在进入模型循环前结束。
                if rec.status == "cancelled":
                    # 将取消结果直接交给调用方。
                    return cancelled
                # 只有 running 状态允许从这里开始执行。
                if rec.status != "running":
                    # 把实际状态带入异常，方便调用方识别运行状态冲突。
                    raise RunStateError(f"运行当前状态为 {rec.status}")
            # 单独捕获保存输入和执行循环期间的异常，以便给 Run 记录失败原因。
            try:
                # 新一轮聊天携带用户文本，审批恢复通常会跳过消息写入。
                if user_text is not None:
                    # 将本轮输入写到当前会话，用 trace_id 关联这次执行。
                    await asyncio.to_thread(self.store.record_turn_start, ctx.thread_id, trace_id,
                                            # 同时传入用户文本和选定附件的哈希，让存储层记录本轮使用的附件版本。
                                            user_text, attachment_hashes=ctx.attachment_hashes)
                    # 等写入成功后再发布 message_saved，订阅方据此得知消息已保存。
                    await ctx.emit("message_saved", {"trace_id": trace_id})
                # 开始记录本阶段的执行时间和追踪信息。
                async with trace_phase(self.store, ctx, start_ms, obs=self.obs,
                                       # 用 review_id 区分普通聊天与审批恢复，phase 用来记录阶段结果。
                                       is_resume=bool(review_id)) as phase:
                    # 这里进入 Agent 主循环。execute_loop 是 build_agent_loop 返回的 run，内部负责模型生成和工具调用。
                    result = await self.execute_loop(ctx, resume=bool(review_id))
                    # 循环返回审批中断时，追踪状态记为 paused，正常返回时记为 ok。
                    phase.status = "paused" if result.get("__interrupt__") else "ok"
            # 保存输入、发布事件或运行循环出现普通异常时，进入失败处理。
            except Exception as exc:
                # 先记录执行错误；并发取消已经生效时，按取消结果返回。
                if run_id:
                    already_cancelled = await self._record_run_failure(run_id, exc)
                    if already_cancelled:
                        return cancelled
                # 让 SDK 或 SSE 调用方收到原始执行异常。
                raise

            # 根据审批结果更新运行记录，再把确认的状态交给调用方。
            if run_id:
                status = await self._finish_run_phase(run_id, review_id, result.get("__interrupt__", []))
                # 更新状态时可能恰好收到另一个请求发起的取消。
                if status == "cancelled":
                    return cancelled
                # 状态更新成功后，将 run_id 和已写入的状态加入返回值。
                result.update(run_id=run_id, status=status)
            # 补上会话、追踪和请求 ID，让调用方能把结果对应到原请求。
            result.update(thread_id=ctx.thread_id, trace_id=trace_id, request_id=ctx.request_id,
                          # 将身份上下文转成字典，同时带回本轮的开始时间。
                          scope=asdict(ctx.auth_scope), start_ms=start_ms)
            # 审批恢复的返回值额外带上来源标记。
            if review_id:
                # 调用方可通过 resume 字段识别这次结果来自审批恢复。
                result["resume"] = True
            # 返回本阶段的执行结果，其中可能包含最终答案或待审批项。
            return result
        # asyncio 任务被取消时单独处理，例如后台任务收到了取消信号。
        except asyncio.CancelledError:
            # 审批恢复任务被取消时，需要核对 Run 是否也被明确取消。
            if run_id and review_id:
                # 从存储读取 Run 的最新状态，以区分任务中断和整轮取消。
                rec = await asyncio.to_thread(service.get_run_by_id, run_id)
                # Run 尚未被标记为 cancelled 时，保留已持久化的审批恢复信息。
                if rec.status != "cancelled":
                    # 审批请求方断开后，后续仍可依据已保存的恢复信息重试。
                    # 继续抛出任务取消异常，让外层感知这次恢复被中断。
                    raise
            # 普通聊天任务被取消，且有可更新的 Run 时，走这里。
            elif run_id:
                # 尝试将 Run 的取消状态持久化。
                await asyncio.to_thread(service.mark_finished, run_id, status="cancelled")
            # 向上层返回统一的取消结果。
            return cancelled
        # 正常返回、报错和任务取消都会执行下面的清理。
        finally:
            # 仅清理前面通过 run_id 登记过的任务。
            if run_id:
                # 如果当前任务仍是该 Run 的所有者，解除关联、停止心跳并清理取消标记。
                service.detach_task(run_id, asyncio.current_task())

    async def _record_run_failure(self, run_id: str, exc: Exception) -> bool:
        """记录执行错误。返回 True 表示已查到并发取消，调用方应返回取消结果。"""
        service = self.run_service
        # 读取和更新失败状态时，存储层本身也可能报错。
        try:
            # 重新读取最新状态，因为执行报错的同时，另一个请求可能已取消 Run。
            rec = await asyncio.to_thread(service.get_run_by_id, run_id)
            # 如果数据库已经记录取消，以该状态作为本次结果。
            if rec.status == "cancelled":
                # 返回取消结果，保留已经写入的取消状态。
                return True
            # 需要核对下游写入回执时保留具体说明，其他异常默认只记录类型名。
            detail = str(exc) if isinstance(exc, WriteReconciliationRequired) else type(exc).__name__
            # 附件版本不可用时，运行记录还要保留可识别的错误码。
            if isinstance(exc, AttachmentVersionUnavailable):
                # 把附件错误码和说明一起保存，供查询接口还原具体原因。
                detail = f"{exc.code}: {exc}"
            # 尝试将仍在运行的 Run 标记为 failed，同时持久化错误详情。
            await asyncio.to_thread(service.mark_finished, run_id, status="failed", error_detail=detail)
        # 处理失败状态期间再次报错时，storage_error 指这次新出现的异常。
        except Exception as storage_error:
            # 如果原始异常要求核对写入回执，调用方仍需看到这条核对提示。
            if isinstance(exc, WriteReconciliationRequired):
                # 向外抛出原始的回执异常，并在异常链里保留存储错误。
                raise exc from storage_error
            # 其余情况向外抛出刚刚捕获的存储错误。
            raise
        # 已尝试写入失败原因，由调用方继续抛出原始异常。
        return False

    async def _finish_run_phase(self, run_id, review_id, tickets) -> str:
        """根据审批结果结束本阶段，返回已确认的 Run 状态。"""
        service = self.run_service
        # 还有待审批项就暂停，全部执行完就完成。
        status = "paused" if tickets else "completed"
        # 恢复审批后结束本阶段时，更新状态还要匹配本次恢复的审批 ID。
        if review_id:
            # 还有后续审批时取第一项的 ID，否则清空待恢复的审批 ID。
            next_review = tickets[0]["review_id"] if tickets else None
            # 把审批恢复的同步存储操作交给工作线程，等待更新结果。
            transition = await asyncio.to_thread(
                # 用原审批 ID 匹配运行记录，并写入新状态和下一项审批 ID。
                self.store.finish_approval_resume, run_id, review_id, status, next_review)
        # 普通聊天首次遇到待审批项时，从这里转入暂停状态。
        elif tickets:
            # 尝试将 Run 标为 paused，并关联第一个待审批项。
            transition = await asyncio.to_thread(service.mark_paused, run_id, tickets[0]["review_id"])
        # 普通聊天执行完且没有待审批项时，走完成分支。
        else:
            # 尝试将仍在运行的 Run 标为 completed。
            transition = await asyncio.to_thread(service.mark_finished, run_id, status=status)
        # 返回 None 表示本次条件更新没有匹配到预期的运行记录。
        if transition is None:
            # 重读状态，确认更新落空是否因为另一个请求先取消了 Run。
            if (await asyncio.to_thread(service.get_run_by_id, run_id)).status == "cancelled":
                # 并发取消已生效，向调用方返回取消结果。
                return "cancelled"
            # 其余状态冲突交给上层处理，避免报告一个没有写入成功的结果。
            raise RunStateError("运行状态已变更")
        return status

    async def run_turn(
        self,
        user_text: str,
        *,
        ctx: Optional[ExecutionContext] = None,
        thread_id: Optional[str] = None,
        scope: Optional[AuthScope] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a new turn under the single-active-run constraint."""
        async with self.run_capacity.slot():
            ctx, _ = await self.prepare_turn_run(
                user_text, ctx=ctx, thread_id=thread_id, scope=scope, request_id=request_id,
            )
            return await self.execute_run_state(ctx, user_text=user_text)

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
        caller = scope or self.default_identity()
        ticket = await self.authorize_approval(decision.review_id, caller, thread_id=thread_id or "")
        decision = replace(decision, approver_id=caller.user_id)
        return await self.start_approval_resume(ticket, decision)

    async def authorize_approval(
        self, review_id: str, caller: AuthScope, *, thread_id: Optional[str]
    ) -> ApprovalTicket:
        ticket = await asyncio.to_thread(self.store.get_approval_ticket, review_id)
        if ticket is None or (thread_id is not None and ticket.thread_id != thread_id):
            raise RunNotFoundError("审批单不存在")

        await enforce_check(
            self.access_controller,
            caller,
            "approval:decide",
            ResourceRef(
                kind="approval",
                id=review_id,
                owner_id=ticket.actor_id,
                attrs={"tool_name": ticket.tool_name, "thread_id": ticket.thread_id},
            ),
        )
        return ticket

    async def start_approval_resume(self, ticket, decision, start=None):
        # Disconnecting the SDK or HTTP caller does not cancel an accepted decision.
        async def handoff():
            if self._stopping:
                raise CapacityExceeded("服务正在关闭")
            async with self.run_capacity.slot() as hold:
                await asyncio.to_thread(self.store.begin_approval_resume, ticket.run_id, decision)
                if self._stopping:
                    return {"run_id": ticket.run_id, "status": "paused"}
                claim = await asyncio.to_thread(self.store.acquire_approval_execution, ticket.run_id, ticket.review_id)
                if self._stopping:
                    await asyncio.to_thread(self.store.finish_approval_resume, ticket.run_id,
                                            ticket.review_id, "paused", ticket.review_id)
                    raise CapacityExceeded("服务正在关闭")
                if start is not None:
                    return await start(claim, hold)
                return await self.execute_resume(ticket, claim)

        return await asyncio.shield(self._own_approval(handoff()))

    async def recover_approval_handoffs(self):
        """Drain committed decisions in the background, within the same run limit."""
        tickets = await asyncio.to_thread(self.store.list_unclaimed_approval_decisions)

        remaining = iter(tickets)

        async def recover():
            for ticket in remaining:
                try:
                    async with self.run_capacity.slot(wait=True):
                        if self._stopping:
                            return
                        claim = await asyncio.to_thread(
                            self.store.acquire_approval_execution, ticket.run_id, ticket.review_id)
                        await self.execute_resume(ticket, claim)
                except RunStateError:
                    continue  # Another worker already claimed this ticket.
                except Exception:
                    logging.getLogger(__name__).exception("Approval recovery failed: %s", ticket.review_id)

        for _ in range(min(len(tickets), self.run_capacity.limit)):
            self._own_approval(recover())

    async def shutdown(self):
        self._stopping = True
        await self.run_service.shutdown()
        if self._approval_owners:
            await asyncio.gather(*self._approval_owners, return_exceptions=True)
        await self.gateway.sync_calls.drain()
        await self.compactor.drain()

    def _own_approval(self, coroutine):
        def finished(task):
            self._approval_owners.discard(task)
            if not task.cancelled():
                error = task.exception()
                if error is not None and not isinstance(error, (RunStateError, CapacityExceeded)):
                    logging.getLogger(__name__).error("Approval execution failed", exc_info=error)

        owner = asyncio.create_task(coroutine)
        self._approval_owners.add(owner)
        owner.add_done_callback(finished)
        return owner

    async def execute_resume(self, ticket, claim):
        scope, trace_id, request_id = claim
        ctx = ExecutionContext(trace_id, ticket.thread_id, AuthScope(**scope), request_id, run_id=ticket.run_id)
        return await self.execute_run_state(ctx, review_id=ticket.review_id)
