"""Domain tools for the official `enterprise_expense` customer delivery pack using `@tool`."""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional

from agent_runtime.framework.core.config import uid
from agent_runtime.framework.core.contracts import ExecutionContext, RiskLevel, canonical_hash
from agent_runtime.framework.tools.decorator import tool


# (quarter-relative month, expense category, amount over policy in yuan)
_EXPENSE_ROWS = (
    (1, "住宿超标", 10000), (1, "机票超标", 7000), (1, "餐饮交通", 4000),
    (2, "住宿超标", 14200), (2, "住宿超标", 5300), (2, "机票超标", 6000), (2, "餐饮交通", 3000),
    (3, "住宿超标", 8500), (3, "住宿超标", 8000), (3, "机票超标", 6000),
    (3, "机票超标", 5000), (3, "餐饮交通", 5000),
)


def create_expense_tools(store: Any, *, approval_writes: Optional[List[Dict[str, Any]]] = None):
    """Build domain tools bound to `PgOssStore`."""

    @tool(risk_level=RiskLevel.READ)
    async def bi_query(region: str, quarter: str, verbose: bool = False) -> str:
        """按大区及季度查询差旅超标数据；默认 verbose=False 已返回完整汇总、分月明细与费用构成，仅在用户明确要求逐条原始流水明细时再传 verbose=True。"""
        area = region.removesuffix("区") + "区"
        if verbose:
            return "\n".join(
                f"ROW#{i:03} | {area} {quarter} | E{i:04} | 第{month}月 | {category} | 超标 ¥{amount:,}"
                for i, (month, category, amount) in enumerate(_EXPENSE_ROWS, 1)
            )
        counts, monthly, categories = Counter(), Counter(), Counter()
        for month, category, amount in _EXPENSE_ROWS:
            counts[month] += 1
            monthly[month] += amount
            categories[category] += amount
        total = sum(monthly.values())
        highest = max(amount for _, _, amount in _EXPENSE_ROWS)
        months = "；".join(f"第{m}月 {counts[m]} 笔 ¥{monthly[m]:,}" for m in sorted(monthly))
        breakdown = "、".join(f"{c} ¥{a:,}（{a / total:.1%}）" for c, a in categories.items())
        return (
            f"{area} {quarter} 差旅超标共 {len(_EXPENSE_ROWS)} 笔，合计 ¥{total:,}，最高单笔 ¥{highest:,}。\n"
            f"分月明细：{months}。\n费用构成：{breakdown}。"
        )

    @tool(risk_level=RiskLevel.HIGH_RISK)
    def submit_approval(
        title: str, amount: float, region: str, ctx: ExecutionContext
    ) -> Dict[str, Any]:
        """向 OA 提交超标专项审批（高危写操作：仅在用户明确要求发起/提交审批时调用；若用户仅要求分析数据或撰写报告，严禁擅自调用，只可在结论中给出审批建议）。"""
        key = ctx.op_key or canonical_hash(
            [ctx.thread_id, ctx.auth_scope.user_id, ctx.request_id, "submit_approval"]
        )
        rows = store.rows(
            """INSERT INTO oa_approvals(approval_id,thread_id,applicant,op_key,title,region,amount)
               VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(op_key)
               DO UPDATE SET op_key=EXCLUDED.op_key RETURNING approval_id,title,amount::text""",
            (
                uid("APR"),
                ctx.thread_id,
                ctx.auth_scope.user_id,
                key,
                title,
                region,
                amount,
            ),
        )
        if approval_writes is not None:
            approval_writes.append({**rows[0], "op_key": key})
        return rows[0]

    # Test/demo helper used to verify the gateway's repeated-call loop breaker.
    @tool(risk_level=RiskLevel.READ)
    async def flaky_lookup(id: str) -> str:
        """演示重复查询熔断"""
        return "查询暂不可用。"

    return [bi_query, submit_approval, flaky_lookup]
