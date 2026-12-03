# Agent Runtime 后端架构

Python 应用通过 `AgentRuntimeApp` 提交请求，参考 HTTP 服务把同一套运行、审批和取消操作开放给工作台。客户工具和插件与后端在同一进程运行。[项目首页](../README.md) · [HTTP / SSE 契约](API.md)

## 服务启动

FastAPI 在应用生命周期内打开 PostgreSQL 连接池、执行核心迁移，创建模型客户端并装配运行时。客户插件可以注册业务工具、中间件、子 Agent 和 HTTP 路由，并通过 `bootstrap_store` 初始化自己的表。装配结束后工具注册表冻结。HTTP 服务退出时回收运行任务、等待摘要任务并关闭连接池。[服务入口](../backend/agent_runtime/api/main.py) · [SDK 装配](../backend/agent_runtime/framework/agent/app.py)

## 一轮差旅审批怎样执行

1. 工作台提交消息后，服务按用户和会话检查归属，在 `agent_runs` 登记运行。数据库唯一索引限制同一会话同时只有一个执行中或待审批的运行。
2. 原生 Python 异步循环组装模型可见的工具、会话摘要和近期消息。上下文裁剪保留工具请求与结果的对应关系。默认模型通过 OpenAI 兼容协议接收输入，模型可调用 `bi_query` 或将查询委派给只读子 Agent。[模型请求](../backend/agent_runtime/framework/context/session_request.py) · [模型适配](../backend/agent_runtime/infra/llm/provider.py)
3. 网关检查参数、权限、风险级别和超时。只读工具可以并行，写工具按序执行。大结果返回预览和 `ref_id`，模型可用 `read_tool_output` 分页。客户工具用 `ctx.op_key` 关联下游写入和业务回执。[工具网关](../backend/agent_runtime/framework/tools/gateway.py)
4. 模型请求 `submit_approval` 时，主循环保存助手的工具请求、已完成的工具结果及待审批票据，然后暂停。审批接口先检查调用方，再以短事务取得恢复执行权。后端执行获批的动作，将结果写回会话，继续处理剩余票据或进入下一步模型推理。[主循环](../backend/agent_runtime/framework/core/workflow.py) · [审批事务](../backend/agent_runtime/infra/pg/approvals.py)
5. 最终答复写入会话并由 SSE 推给工作台。子 Agent 使用独立的内存消息列表和收窄的只读工具集。主工作流和子 Agent 均调用 `run_model_tool_loop`。主工作流负责持久化和暂停审批，子 Agent 在内存中保存消息。输入转换和额外上下文按各自的执行上下文缓存，每一步仍调用模型回调。[模型单步执行](../backend/agent_runtime/framework/core/model_step.py) · [只读子 Agent](../backend/agent_runtime/framework/tools/subagent.py)

## 持久化与恢复

| 要查询的内容 | 存放位置 | 关联标识 |
| --- | --- | --- |
| 会话、消息、摘要、回复反馈 | PostgreSQL 的 `agent_threads`、`session_messages`、`session_summaries`、`message_feedback` | `thread_id`、`trace_id` |
| 运行状态、审批决定和消费情况 | `agent_runs`、`tool_approvals` | `run_id`、`review_id` |
| 一次运行的步骤、耗时及父子关系 | `runtime_traces`、`agent_spans` | `trace_id`、`span_id` |
| 附件版本、校验值、大输出及有效期 | `workspace_files`、`tool_outputs` 保存元数据，本地卷保存原件和提取文本 | `thread_id` 和逻辑路径、`ref_id` |

后台执行与浏览器的 SSE 连接分开。刷新或断线后，客户端可以查询 `/api/v1/state` 或 `/api/v1/runs/{run_id}`，再从消息接口恢复已经写入的内容。SSE 通道有界，慢消费者达到容量限制时会关闭连接。审批冲突在开启恢复流之前返回 HTTP 409。取消运行时会为当前工具批次补齐缺失结果；外部业务系统已受理的写入应按业务回执核对。[流式接口](../backend/agent_runtime/api/chat_stream.py) · [运行状态](../backend/agent_runtime/infra/pg/runs.py)

## 附件与模型输入

本地文件存储验证相对路径，在目标目录写入临时文件并原子替换。工作区逻辑路径由 PostgreSQL 映射到具体文件版本。文本和办公文档可分页读取；图片和 PDF 视觉页在构造模型请求时读取原件、缩放并编码，消息中保存轻量引用。PDF 文本按页面坐标提取，文本工具结果同时携带对应原页的引用，复杂表格或扫描页可调用 `read(path, page=3, mode="vision")` 查看指定页。[文件存储](../backend/agent_runtime/infra/files.py) · [文档解析](../backend/agent_runtime/infra/documents.py) · [视觉输入](../backend/agent_runtime/infra/vision.py)

## 身份与业务扩展

| 接口 | 职责 |
| --- | --- |
| `IdentityResolver.resolve` | 将请求转为 `AuthScope`。默认实现读取请求头，接入客户门户时由网关或客户解析器验证身份。 |
| `AccessController.check` | 根据调用人、动作和资源判断授权。默认审批限于创建者，客户可实现跨人审批。审批人取自调用方身份。 |
| `SkillProvider`、`RagProvider` | 客户实现带权限过滤的目录、正文读取和检索。SDK 注册 `list_skills`、`get_skill`、`search_knowledge`。 |
| `AgentMiddleware`、`AgentPlugin` | 接入输入处理、模型或工具前后的业务逻辑、客户工具、子 Agent、页面元信息及自定义路由。 |

默认身份下，会话、运行、Trace 和工作区由创建者访问。子 Agent 的工具范围取父级权限与子 Agent 声明范围的交集。[身份与权限](../backend/agent_runtime/framework/core/security/) · [扩展协议](../backend/agent_runtime/framework/core/protocols.py)

## 观测

通过工作台的 Trace ID 可以把 PostgreSQL 中的模型、工具、子 Agent 步骤与 stdout 里的 JSON 日志关联起来。`/api/v1/state` 返回步骤、上下文预算和近期事件。默认的近期事件缓冲位于进程内，重启后仍可从数据库查询历史步骤。需要集中日志和指标时，应用通过 `create_app(observability=...)` 提供适配器及其启动、关闭逻辑。[基础观测](../backend/agent_runtime/infra/observability.py) · [状态接口](../backend/agent_runtime/api/state.py)
