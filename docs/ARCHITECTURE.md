# Agent Runtime 后端架构

Python 应用通过 `AgentRuntimeApp` 提交请求，参考 HTTP 服务把同一套运行、审批和取消操作开放给工作台。客户工具和插件与后端在同一进程运行。[项目首页](../README.md) · [HTTP / SSE 契约](API.md)

## 模块分层与启动

- **装配与生命周期**：FastAPI 在 `lifespan` 中打开 PostgreSQL 连接池、初始化核心表、创建模型客户端并装配 `AgentRuntimeApp`。装配层已按职责拆分为三块：
  - [app.py](../backend/agent_runtime/framework/agent/app.py)：插件/工具/子 Agent 装配与 `registry.freeze()`、`shutdown()`；
  - [runner.py](../backend/agent_runtime/framework/agent/runner.py)：`RunLifecycleMixin`，负责会话准入、Run 状态机执行与失败/取消收口；
  - [approvals.py](../backend/agent_runtime/framework/agent/approvals.py)：`ApprovalHandoffMixin`，负责审批鉴权、防断连异步接力与重启补偿恢复。
- **服务退出**：`shutdown()` 标记停机、取消在跑任务；对**尚未消费票据的审批恢复任务**安全回退为 `paused`，重启后由 `recover_approval_handoffs()` 自动接管；随后排空同步工具线程与后台摘要任务并关闭连接池。[服务入口](../backend/agent_runtime/api/main.py)

## Run 状态机与审批恢复

```mermaid
stateDiagram-v2
    [*] --> running : prepare_turn_run / 创建 Run
    running --> completed : 模型输出最终答复
    running --> paused : 命中 HIGH_RISK 工具生成审批单
    running --> cancelled : 用户 Abort / 停机取消普通对话
    running --> failed : 未捕获异常 / 租约超时回收
    paused --> running : acquire_approval_execution 抢占恢复权
    paused --> cancelled : 用户 Abort 或审批单过期 (410)
    running --> paused : 优雅停机且票据未消费 (重启后恢复)
    completed --> [*]
    cancelled --> [*]
    failed --> [*]
```

## 一轮对话与审批怎样执行

1. **准入与并发锁**：服务校验用户与会话归属，在 `agent_runs` 登记 Run；PG 部分唯一索引限制同一会话同时只有一个 `running` 或 `paused` 运行。
2. **上下文组装、微压缩与 Token 护栏**：[AgentTurnExecutor](../backend/agent_runtime/framework/core/workflow.py) 驱动原生异步循环 `run_model_tool_loop`，按模型窗口预算裁剪历史与摘要（保持 `assistant(tool_calls)` 与 `tool` 成对不破坏）；当历史超过窗口 50% 时先对早于最近 2 轮的大工具输出做零成本内存微压缩，并按 `AGENT_MAX_TOKENS_PER_RUN`（与子 Agent 共享计数）做单 Run 累计 Token 护栏。[模型请求](../backend/agent_runtime/framework/context/session_request.py) · [模型单步执行](../backend/agent_runtime/framework/core/model_step.py)
3. **上游容错与熔断**：[OpenAICompatibleProvider](../backend/agent_runtime/infra/llm/provider.py) 对瞬态 429/5xx/超时/空闲断连（`RemoteProtocolError`）执行指数退避重试，并内置连续失败熔断器（默认连续 5 次上游失败熔断 15 秒，快速失败抛出 `CapacityExceeded` 保护并发槽位）。
4. **工具网关与写幂等**：[ToolGateway](../backend/agent_runtime/framework/tools/gateway.py) 校验参数、ACL、风险等级与超时；只读工具可并行，写工具按序执行。大结果落盘返回预览和 `ref_id` 供 `read_tool_output` 分页。写工具在派发前先落 `dispatched_writes` 票据，异常或断连时转为 `WriteOutcomeUnknown` / `WriteReceiptError` 保留 `op_key` 供核对。
5. **高危审批与结构化澄清（`ask_user`）**：命中 `HIGH_RISK` 写工具或内置 `ask_user(question, options)` 时保存已完成结果与票据并暂停释放名额（澄清票据 `summary.kind="clarification"`）；用户点击选项或同意后短事务抢占恢复权，并将 `reason` 透传给工具继续执行。[审批事务](../backend/agent_runtime/infra/pg/approvals.py)
6. **只读子 Agent**：子 Agent 复用 `run_model_tool_loop`，拥有独立内存消息列表、按自身 `model_name` 计算的 `ContextBudget`，以及父级与声明范围交集的只读工具集。[只读子 Agent](../backend/agent_runtime/framework/tools/subagent.py)

## 持久化与恢复

| 要查询的内容 | 存放位置 | 关联标识 |
| --- | --- | --- |
| 会话、消息、摘要、回复反馈 | PostgreSQL `agent_threads`、`session_messages`、`session_summaries`、`message_feedback` | `thread_id`、`trace_id` |
| 运行状态、审批决定和消费情况 | `agent_runs`、`tool_approvals` | `run_id`、`review_id` |
| 一次运行的步骤、耗时及父子关系 | `runtime_traces`、`agent_spans` | `trace_id`、`span_id` |
| 附件版本、校验值、大输出及有效期 | `workspace_files`、`tool_outputs` 保存元数据，本地卷保存原件和提取文本 | `thread_id` + 逻辑路径、`ref_id` |

后台执行与浏览器 SSE 连接解耦；断线或刷新后可通过 `/api/v1/state`、`/api/v1/runs/{run_id}` 与消息接口恢复完整状态。[流式接口](../backend/agent_runtime/api/chat_stream.py) · [运行状态](../backend/agent_runtime/infra/pg/runs.py)

## 附件与多模态输入

本地文件存储校验相对路径并通过临时文件原子替换落盘；工作区逻辑路径由 PG 映射到具体版本。内置 `read` 支持 `query` 全文关键词定位（返回全部命中 `offset` / PDF 页码与片段）与分页点读，内置 `write` 支持整文件覆盖（`content`）与精确局部替换（`old_text`/`new_text`）；图片与 PDF 视觉页在构造模型请求时按需读取原件、缩放并编码（消息体仅存轻量引用）。PDF 支持 `read(path, page=3, mode="vision")` 查看原页图。[文件存储](../backend/agent_runtime/infra/files.py) · [文档解析](../backend/agent_runtime/infra/documents.py) · [视觉输入](../backend/agent_runtime/infra/vision.py)

## 身份、扩展与观测

| 接口 | 职责 |
| --- | --- |
| `IdentityResolver.resolve` | 将请求解析为 `AuthScope`（默认读 `X-User-Id`，生产可接入网关/SSO） |
| `AccessController.check` | 资源点级 Fail-Closed 授权（默认审批限于创建者，支持自定义跨人审批） |
| `SkillProvider` / `RagProvider` | 客户自实现带权限过滤的技能目录与知识库检索，内核按需注册对应工具 |
| `AgentMiddleware` / `AgentPlugin` | 挂接输入转换、工具拦截、业务工具、子 Agent、UI 元信息与自定义路由 |

默认观测使用 PG Trace 表 + stdout JSON 日志，通过 `trace_id` 关联模型、工具与子 Agent 步骤；需要 Prometheus / Loki / Grafana 时通过 `create_app(observability=...)` 外挂（见 [enterprise_expense](../examples/enterprise_expense/README.md)）。[身份与权限](../backend/agent_runtime/framework/core/security/) · [扩展协议](../backend/agent_runtime/framework/core/protocols.py) · [基础观测](../backend/agent_runtime/infra/observability.py)
