"""Health and metadata routes for the runtime and Studio."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from agent_runtime import __version__ as SDK_VERSION
from agent_runtime.api.deps import caller_scope_async
from agent_runtime.framework.core.config import call_sync_or_async
from agent_runtime.framework.core.contracts import PROTOCOL_VERSION
from agent_runtime.framework.core.model_step import filter_visible_tools
from agent_runtime.framework.core.security import AccessControlError

router = APIRouter(tags=["System & Metadata"])


@router.get("/health", summary="服务健康检查（存储 + LLM 模式）")
def health(req: Request):
    runtime = req.app.state.runtime
    store = runtime.store
    store.check_health()
    return {
        "ok": True,
        "status": "ok",
        "sdk_version": SDK_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "storage": "ok",
        **{name: "ok" for name in getattr(req.app.state, "storage_components", ())},
        **runtime.model.config.public(),
    }


@router.get("/meta", summary="获取框架协议版本、已启用插件、工具清单与 UI 元信息")
async def app_meta(req: Request):
    runtime = req.app.state.runtime
    scope = await caller_scope_async(req)
    skills = []
    if runtime.skill_provider is not None:
        items = await call_sync_or_async(runtime.skill_provider.list_skills, scope, "")
        skills = [s.to_dict() for s in items]
    try:
        specs = await filter_visible_tools(
            runtime.registry,
            scope,
            access_controller=runtime.access_controller,
            include_subagents=True,
        )
    except AccessControlError as exc:
        raise HTTPException(503, str(exc)) from exc
    visible_tools = [
        {
            "name": s.name,
            "description": s.description,
            "risk_level": s.risk_level.value,
            "is_subagent": s.is_subagent,
        }
        for s in specs
    ]
    return {
        "sdk_version": SDK_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "extensions": [e.name for e in runtime.extensions],
        "sse_events": [
            "meta",
            "message_saved",
            "token",
            "step_saved",
            "tool_status",
            "subagent_status",
            "approval_required",
            "done",
            "cancelled",
            "error",
        ],
        **runtime.metadata().to_dict(),
        "model_config": runtime.model.config.public() if hasattr(runtime.model, "config") else None,
        "tools": visible_tools,
        "skills": skills,
    }
