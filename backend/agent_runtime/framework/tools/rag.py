"""Thin RAG Harness adapter: wires any customer `RagProvider` into `search_knowledge` & citations."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Optional, Sequence, Tuple

from agent_runtime.framework.core.config import call_sync_or_async
from agent_runtime.framework.core.contracts import ExecutionContext, RiskLevel
from agent_runtime.framework.core.model_step import can_list_tool
from agent_runtime.framework.core.protocols import AgentMiddleware, RagHit, RagProvider, RagResult
from agent_runtime.framework.tools.registry import ToolRegistry, ToolSpec


async def _call_retrieve(provider: RagProvider, *, scope, query: str, top_k: int, ctx: ExecutionContext) -> RagResult:
    res = await call_sync_or_async(provider.retrieve, scope=scope, query=query, top_k=top_k, ctx=ctx)
    if isinstance(res, RagResult):
        return res
    raise TypeError(f"RagProvider.retrieve must return RagResult, got {type(res).__name__}")


def format_rag_hits(hits: Sequence[RagHit]) -> str:
    """Format grounded retrieval hits into numbered [1], [2]... reference blocks."""
    blocks = []
    for i, h in enumerate(hits, 1):
        loc = f" - {h.section}" if h.section else ""
        src = f" (来源: {h.source_url})" if h.source_url else ""
        blocks.append(f"[{i}] 《{h.title}》{loc}{src}\n{h.content}")
    return "\n\n".join(blocks)


class RagAutoInjectMiddleware(AgentMiddleware):
    """Optional `extra_context` auto-injection mode bounded by kernel `ContextBudget`."""

    name = "rag_auto_inject"

    def __init__(
        self,
        provider: RagProvider,
        *,
        access_controller: Optional[Any] = None,
        top_k: int = 3,
    ) -> None:
        self._provider = provider
        self._access_controller = access_controller
        self._top_k = top_k
        self._turn_cache: "OrderedDict[Tuple[str, Any, str], Optional[str]]" = OrderedDict()

    async def extra_context(self, latest_user_text: str, ctx: ExecutionContext) -> Optional[str]:
        query = (latest_user_text or "").strip()
        if not query:
            return None

        allowed = ctx.auth_scope.allowed_tools
        if allowed is not None and "search_knowledge" not in allowed:
            return None
        if not await can_list_tool(self._access_controller, ctx.auth_scope, "search_knowledge"):
            return None

        cache_key = (ctx.trace_id, ctx.auth_scope, query)
        if ctx.trace_id and cache_key in self._turn_cache:
            self._turn_cache.move_to_end(cache_key)
            return self._turn_cache[cache_key]

        res = await _call_retrieve(
            self._provider, scope=ctx.auth_scope, query=query, top_k=self._top_k, ctx=ctx
        )
        if res.status != "ok" or (not res.hits and not res.formatted_context):
            if ctx.trace_id:
                self._turn_cache[cache_key] = None
            return None
        grounded = res.formatted_context or format_rag_hits(res.hits)
        rendered = f"[知识库参考资料 - 仅在引用时标注来源编号]\n{grounded}"
        if ctx.trace_id:
            self._turn_cache[cache_key] = rendered
            while len(self._turn_cache) > 64:
                self._turn_cache.popitem(last=False)
        return rendered


def register_rag_tool(
    registry: ToolRegistry,
    provider: RagProvider,
    *,
    top_k: int = 4,
) -> None:
    """Register standard read-only `search_knowledge` tool backed by `provider`."""

    async def _search_knowledge(args: dict, ctx: ExecutionContext) -> str:
        q = args.get("query")
        if not isinstance(q, str) or not q.strip():
            return "[NO_HIT] 缺少检索词。"
        res = await _call_retrieve(
            provider, scope=ctx.auth_scope, query=q.strip(), top_k=top_k, ctx=ctx
        )
        if res.status == "ok":
            return res.formatted_context or format_rag_hits(res.hits) or "[NO_HIT] 知识库中未检索到相关文档，请勿编造结论。"
        if res.formatted_context:
            return res.formatted_context
        if res.status == "no_hit":
            return "[NO_HIT] 知识库中未检索到相关文档，请勿编造结论。"
        return f"[{res.status.upper()}] {res.error or '未找到足够依据。'}"

    registry.register(
        ToolSpec(
            name="search_knowledge",
            description="检索业务知识库文档并返回带编号出处的参考依据。",
            risk_level=RiskLevel.READ,
            handler=_search_knowledge,
            parameters_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        )
    )
