# Agent Runtime 后端架构

Python 应用通过 `AgentRuntimeApp` 提交请求，参考 HTTP 服务把同一套运行、审批和取消操作开放给工作台。客户工具和插件与后端在同一进程运行。[项目首页](../README.md) · [HTTP / SSE 契约](API.md) · [可插拔存储契约](STORAGE_CONTRACT.md)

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

`transform_user_input` 在保存新消息前执行一次。工作台和会话标题保留原文，模型后续对话和后台摘要使用转换后的文本。新增或修改转换规则不会重写已有历史和摘要。`on_before_model` 的每个观察者拿到独立的消息副本。

1. **准入与并发锁**：服务校验用户与会话归属，在 `agent_runs` 登记 Run；PG 部分唯一索引限制同一会话同时只有一个 `running` 或 `paused` 运行。
2. **上下文组装、微压缩、有界摘要与 Token 护栏**：[AgentTurnExecutor](../backend/agent_runtime/framework/core/workflow.py) 驱动原生异步循环 `run_model_tool_loop`，按模型窗口预算裁剪历史与摘要（保持 `assistant(tool_calls)` 与 `tool` 成对不破坏）；当历史超过窗口 50% 时先对早于最近 2 轮的大工具输出做零成本内存微压缩，并按 `AGENT_MAX_TOKENS_PER_RUN`（与子 Agent 共享计数，审批恢复时从本轮消息恢复预算和累计用量）做单 Run 累计 Token 护栏。后台增量摘要（[SessionCompactor](../backend/agent_runtime/framework/context/compaction.py)）受全局并发上限（`AGENT_MAX_CONCURRENT_COMPACTIONS`）和有界队列（`AGENT_MAX_PENDING_COMPACTIONS`）保护，按会话合并去重、超载延后。[模型请求](../backend/agent_runtime/framework/context/session_request.py) · [模型单步执行](../backend/agent_runtime/framework/core/model_step.py)
3. **上游容错与熔断**：[OpenAICompatibleProvider](../backend/agent_runtime/infra/llm/provider.py) 对瞬态 429/5xx/超时/空闲断连（`RemoteProtocolError`）执行指数退避重试，并内置连续失败熔断器（默认连续 5 次上游失败熔断 15 秒，快速失败抛出 `CapacityExceeded` 保护并发槽位）。
4. **工具网关与写幂等**：[ToolGateway](../backend/agent_runtime/framework/tools/gateway.py) 以 `ToolSpec.parameters_schema` 为唯一规则校验参数（`@tool` 支持 `Literal`/`Enum` 并在注册期对不支持类型直接抛 `TypeError`）、ACL、风险等级与超时；连续只读调用可并行，遇到写操作先等待前面的读取完成。恢复时跳过已有回执的调用。任一写入明确失败或审批被拒后，跳过同批后续普通写入和高风险写入，只读调用仍可执行。大结果落盘返回预览和 `ref_id` 供 `read_tool_output` 分页。写工具在派发前通过 `store.record_write_dispatch` 落盘 `dispatched_writes` 票据，异常或断连时转为 `WriteOutcomeUnknown` / `WriteReceiptError` 保留 `op_key` 供核对。
5. **高危审批与结构化澄清（`ask_user`）**：命中 `HIGH_RISK` 写工具（`summary.kind="approval"`）或内置 `ask_user(question, options)`（`summary.kind="clarification"`）时共用暂停态与 `tool_approvals` 持久化。**当同一批工具调用包含 `ask_user` 时，澄清暂停先于所有待确认写操作执行**；用户回复恢复后，提问前生成的旧写调用不会带旧参数直接执行，而是写入 `deferred_until_clarification` 工具结果交由模型结合用户回答重新决策。[审批事务](../backend/agent_runtime/infra/pg/approvals.py)
6. **只读子 Agent**：子 Agent 复用 `run_model_tool_loop`，拥有独立内存消息列表、按自身 `model_name` 计算的 `ContextBudget`，以及父级与声明范围交集的只读工具集。[只读子 Agent](../backend/agent_runtime/framework/tools/subagent.py)

## 持久化与恢复

| 要查询的内容 | 存放位置 | 关联标识 |
| --- | --- | --- |
| 会话、消息、摘要、回复反馈 | PostgreSQL `agent_threads`、`session_messages`、`session_summaries`、`message_feedback` | `thread_id`、`trace_id` |
| 运行状态、审批决定和消费情况 | `agent_runs`、`tool_approvals` | `run_id`、`review_id` |
| 一次运行的步骤、耗时及父子关系 | `runtime_traces`、`agent_spans` | `trace_id`、`span_id` |
| 附件版本、校验值、大输出及有效期 | `workspace_files`、`workspace_upload_versions`、`tool_outputs` 保存元数据与 `expires_at`，本地卷或对象存储保存原件和提取文本 | `thread_id` + 逻辑路径、`ref_id` |
| 持久化物理删除与补偿队列 | `pending_blob_deletions`（及数据库不可用时的本地原子 `.orphan_blobs/` spool 目录） | `oss_key` |

- **容量配额、锁协议与统一数据回收**：工作区写入通过 PG 事务级 advisory lock 串行校验单用户与全局存储配额，并检查磁盘低水位保护；所有读路径（当前文件、历史版本、外溢工具结果）在读取完成前持有 `FOR SHARE`，与后台定时 GC（[gc.py](../backend/agent_runtime/infra/pg/gc.py)，`FOR UPDATE SKIP LOCKED`）严格协同。回收任务先取消票据过期且未答复的暂停运行。仍在运行或等待恢复的会话继续保留文件；全部删除入口统一在事务内登记 `pending_blob_deletions`，失败项按指数退避公平重试。
- **后台执行解耦**：后台执行与浏览器 SSE 连接解耦；断线或刷新后可通过 `/api/v1/state`、`/api/v1/runs/{run_id}` 与消息接口恢复已保存的步骤和工具回执。运行中尚无回执的调用显示为等待回执，未保存的流式草稿无法通过刷新找回。[流式接口](../backend/agent_runtime/api/chat_stream.py) · [运行状态](../backend/agent_runtime/infra/pg/runs.py)

## 附件与多模态输入

本地文件存储校验相对路径并通过临时文件原子替换落盘；工作区逻辑路径由 PG 映射到具体版本。内置 `read` 支持 `query` 全文关键词定位（返回全部命中 `offset` / PDF 页码与片段）与分页点读，内置 `write` 支持整文件覆盖（`content`）与精确局部替换（`old_text`/`new_text`）；图片与 PDF 视觉页在构造模型请求时按需读取原件、缩放并编码（消息体仅存轻量引用）。PDF 支持 `read(path, page=3, mode="vision")` 查看原页图。[文件存储](../backend/agent_runtime/infra/files.py) · [文档解析](../backend/agent_runtime/infra/documents.py) · [视觉输入](../backend/agent_runtime/infra/vision.py)

## 身份、扩展与观测

| 接口 | 职责 |
| --- | --- |
| `IdentityResolver.resolve` | 将请求解析为 `AuthScope`（默认读 `X-User-Id`，生产可接入网关/SSO） |
| `AccessController.check` | 资源点级 Fail-Closed 授权（默认审批限于创建者，支持自定义跨人审批） |
| `SkillProvider` / `RagProvider` | 客户自实现带权限过滤的技能目录与知识库检索，内核按需注册对应工具 |
| `AgentMiddleware` / `AgentPlugin` | 挂接输入转换、工具拦截、业务工具、子 Agent、UI 元信息与自定义路由 |
| `StorageProtocol` / `ObjectStoreProtocol` | 可插拔存储契约：支持仅替换对象存储（S3/OSS/MinIO）或全量替换持久层，附带 `agent_runtime.testing` 可复用契约测试套件（见 [STORAGE_CONTRACT.md](STORAGE_CONTRACT.md)） |

默认观测使用 PG Trace 表 + stdout JSON 日志，通过 `trace_id` 关联模型、工具与子 Agent 步骤；需要 Prometheus / Loki / Grafana 时通过 `create_app(observability=...)` 外挂（见 [enterprise_expense](../examples/enterprise_expense/README.md)）。[身份与权限](../backend/agent_runtime/framework/core/security/) · [扩展协议](../backend/agent_runtime/framework/core/protocols.py) · [基础观测](../backend/agent_runtime/infra/observability.py)
