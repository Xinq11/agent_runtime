"""Minimal `AgentPlugin` template — zero Prometheus/Loki/custom DB boilerplate."""

from __future__ import annotations

from agent_runtime import AgentPlugin, AppMetadata, ExecutionContext, QuickPromptSpec, RiskLevel, tool


@tool(risk_level=RiskLevel.READ)
async def get_order_status(order_id: str, ctx: ExecutionContext) -> dict:
    """按订单号查询当前履约状态。"""
    return {
        "order_id": order_id,
        "status": "shipped",
        "carrier": "SF-Express",
        "queried_by": ctx.auth_scope.user_id,
    }


class MinimalPlugin(AgentPlugin):
    name = "minimal_plugin"
    system_prompt = "你是订单查询助手。查询订单状态前必须先调用 `get_order_status` 工具核实。"

    def metadata(self) -> AppMetadata:
        return AppMetadata(
            app_name="Order Assistant",
            subtitle="Minimal Plugin",
            plugin_name=self.name,
            welcome_title="今天想查哪笔订单？",
            welcome_description="最简业务插件模板：仅注册一个 `@tool` 即可接入 Agent Runtime。",
            quick_prompts=(
                QuickPromptSpec(
                    title="查询订单状态",
                    hint="调用自定义只读工具 get_order_status",
                    prompt="帮我查一下订单 ORD-2026001 的当前状态",
                ),
            ),
        )

    def register_tools(self, *, registry, store, model, gateway, obs) -> None:
        registry.register(get_order_status)


__all__ = ["MinimalPlugin", "get_order_status"]
