"""System routes: health probe, Studio/SDK metadata, Prometheus metrics, and model settings."""

from __future__ import annotations

from dataclasses import replace
import os
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from agent_runtime import __version__ as SDK_VERSION
from agent_runtime.api.deps import (
    caller_scope_async,
    require_access_async,
)
from agent_runtime.api.schemas import ModelConfigUpdateRequest
from agent_runtime.framework.core.config import DEFAULT_BASE, PROVIDER_DEFAULT_BASE_URLS, call_sync_or_async
from agent_runtime.framework.core.contracts import PROTOCOL_VERSION
from agent_runtime.framework.core.model_step import filter_visible_tools
from agent_runtime.framework.core.security import AccessControlError, ResourceRef

router = APIRouter(tags=["System & Metadata"])


@router.get("/health", summary="服务健康检查（PG + MinIO + LLM 模式）")
def health(req: Request):
    runtime = req.app.state.runtime
    store = runtime.store
    store.rows("SELECT 1")
    store.oss.head_bucket()
    return {
        "ok": True,
        "status": "ok",
        "sdk_version": SDK_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "postgres": "ok",
        "minio": "ok",
        **runtime.model.config.public(),
    }


@router.get("/meta", summary="获取框架协议版本、已启用插件、工具清单与 UI 元信息")
async def app_meta(req: Request):
    runtime = req.app.state.runtime
    scope = await caller_scope_async(req)
    skills = []
    if runtime.skill_provider is not None:
        items = await call_sync_or_async(runtime.skill_provider.list_skills, scope, "")
        skills = [
            {
                "slug": s.slug,
                "description": s.description,
                "tags": list(s.tags),
                "resources": list(s.resources),
            }
            for s in items
        ]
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
            "token",
            "tool_status",
            "subagent_status",
            "approval_required",
            "done",
            "cancelled",
            "error",
        ],
        **runtime.metadata().to_dict(),
        "tools": visible_tools,
        "skills": skills,
    }


@router.get("/config/model", summary="查询当前模型 Provider 配置")
async def get_model(req: Request):
    return req.app.state.runtime.model.config.public()


@router.post("/config/model", summary="热更新当前进程模型配置")
async def update_model(req: Request, payload: ModelConfigUpdateRequest):
    runtime = req.app.state.runtime
    scope = await caller_scope_async(req)
    await require_access_async(req, scope, "system:update_model", ResourceRef("system"))
    body = payload.model_dump(exclude_none=True)
    current = runtime.model.config
    if "mode" in body and "base_url" not in body:
        preset_url = PROVIDER_DEFAULT_BASE_URLS.get(str(body["mode"]).strip())
        if preset_url:
            body["base_url"] = preset_url
    cfg = replace(current, **{k: str(v).strip() for k, v in body.items()})
    base = urlsplit(cfg.base_url)
    extra_hosts = {
        h.strip()
        for h in os.getenv("AGENT_TRUSTED_LLM_HOSTS", "").split(",")
        if h.strip()
    }
    trusted = {
        urlsplit(DEFAULT_BASE).netloc,
        "api.deepseek.com",
        "api.openai.com",
        "dashscope.aliyuncs.com",
        *extra_hosts,
    }
    if (
        not base.hostname
        or base.netloc not in trusted
        or base.username
        or base.query
        or base.fragment
        or (
            base.scheme != "https"
            and (base.scheme, base.netloc) != (urlsplit(DEFAULT_BASE).scheme, urlsplit(DEFAULT_BASE).netloc)
            and base.netloc not in extra_hosts
        )
    ):
        raise HTTPException(
            422,
            "请使用受信任的模型服务端点（DeepSeek / OpenAI / Qwen，或部署时通过 DEEPSEEK_BASE_URL / AGENT_TRUSTED_LLM_HOSTS 放行）",
        )
    if cfg.mode not in set(PROVIDER_DEFAULT_BASE_URLS) or not cfg.model:
        raise HTTPException(
            422,
            f"不支持的 mode '{cfg.mode}'（支持 {sorted(PROVIDER_DEFAULT_BASE_URLS)}），或缺少有效的 model 名称",
        )
    if base.netloc != urlsplit(current.base_url).netloc and "api_key" not in body:
        cfg = replace(cfg, api_key="")
    new_cfg = replace(cfg, base_url=cfg.base_url.rstrip("/"))
    updater = getattr(runtime, "update_model_config", None)
    if updater is not None:
        updater(new_cfg)
    else:
        runtime.model.config = new_cfg
    return runtime.model.config.public()


metrics_router = APIRouter(tags=["Observability"])


@metrics_router.get("/metrics", summary="Prometheus 指标暴露端点")
def metrics(req: Request):
    return Response(
        generate_latest(req.app.state.runtime.obs.prom),
        headers={"Content-Type": CONTENT_TYPE_LATEST},
    )
