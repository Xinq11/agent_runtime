# Agent Runtime 架构评审

## 目标边界

- 每个客户基于 SDK 独立开发、独立部署。内核只需要可信的 `user_id`。
- 会话由创建者读取和继续。消息、工作区、工具输出和会话 Trace 沿用同一归属规则。
- **Harness SDK 管执行。** 负责上下文与执行循环、工具调用、子 Agent 注册与委派、会话恢复和观测。
- **客户应用管业务权限。** 客户通过 `AgentPlugin` 注册工具，给工具标注风险等级，决定谁有资格审批、谁能读哪些文档或使用哪些 Skill。
- **高危工具触发人工确认。** SDK 在执行 `HIGH_RISK` 工具前暂停。客户应用返回可信审批决定；SDK 核对审批单、原调用参数和任务状态。批准后从检查点恢复并消费审批单，拒绝则跳过本次工具调用，重复确认不会重复执行。
- **RAG 和 Skills 管理后台独立交付。** 文档和 Skill 的上传、存储、版本、发布和授权归管理应用。客户可选用参考后台，也可通过工具接入已有系统。

## LangGraph 与 Harness 的分工

- **已复用。** 主 Agent 用 LangGraph 的 `StateGraph` 编排模型与工具循环，用 checkpointer 保存进度，通过 `interrupt()` 和 `Command(resume=...)` 暂停与恢复。[主执行图](backend/agent_runtime/framework/core/workflow.py#L357)
- **Harness 保留。** 工具网关按风险等级触发审批，核验票据与调用参数，并用 `op_key` 防止重复执行。这些规则由所有客户插件共用。[工具网关](backend/agent_runtime/framework/tools/gateway.py#L194)
- **待评估。** 子 Agent 仍用独立循环调模型和工具。评估复用主执行图或 LangGraph 子图能否减少重复维护，同时保留独立上下文、只读工具范围和步数上限。[子 Agent 执行器](backend/agent_runtime/framework/tools/subagent.py#L81)

## 要改什么

1. **统一归属校验。** SDK 和 HTTP 都按会话创建者鉴权；通过 `run_id`、`trace_id`、`ref_id` 访问时也要校验归属。
2. **移除内核的 `tenant_id`。** 更新身份契约、请求头、PG 查询和约束。迁移前核对历史用户和幂等键冲突，保留审批记录与 OSS 对象引用。
3. **拆出管理应用。** 将 RAG、Skills 的表、迁移、仓储、管理路由和页面移出 SDK 的安装与启动路径。参考 Demo 可同时装配 SDK 和管理应用。
4. **收敛接入。** SDK 与 HTTP 共用 Run 创建、取消和恢复逻辑。插件只提交 `SubAgentProfile`，由 SDK 装配模型和网关。

## 验收

- 同一部署内，用户 B 即使知道用户 A 的会话或输出 ID，也无法读取或操作 A 的会话。
- 只安装 SDK，不建 RAG 或 Skills 表、不启动管理后台，也能跑通子 Agent 委派和高危工具的暂停、批准、恢复。拒绝或取消后不执行原调用，重复批准不产生第二次写入。取消后原会话可继续。
- 客户 A 用官方扩展，客户 B 用自有知识平台。两者共用同一版本 SDK，受限文档和 Skill 只对有权用户可见。
