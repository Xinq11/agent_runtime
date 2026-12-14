# Agent Runtime HTTP & SSE 接口契约文档（v1.1）

> 本文档面向**前端工程师与二次开发团队**：本框架的 React 前端仅为官方参考实现，任意自定义前端（React / Vue / 门户 / 小程序 / CLI）均只需对接本文档的 **HTTP + SSE 1.1 协议**，无需阅读后端代码。
>
> 在线交互式 OpenAPI / Swagger 文档：`http://<host>:8000/docs`（JSON Schema：`http://<host>:8000/openapi.json`）。

---

## 1. 基础约定与身份认证

协议 1.1 沿用 `/api/v1`。HTTP 的 `protocol_version` 和 SSE 信封的 `schema_version` 均为 `1.1`。相对 1.0，新增 `token.model_step`、`step_saved` 事件和 `tool_status.phase=skipped`。客户端应忽略不认识的事件，按 `model_step` 关联步骤，并将 `skipped` 视为未执行。SDK 包版本单独管理。

- **标准前缀**：`/api/v1`。
- **身份隔离 Header**（SDK 不内置角色门槛，不传 Header 时默认归属 `default` 用户；二开客户可通过网关或自定义 `IdentityResolver` 接入自有登录态）：
  | Header | 说明 | 示例 |
  |---|---|---|
  | `X-User-Id` | 可选操作人用户 ID（所有会话、`run_id`、`trace_id`、`ref_id` 均按此归属隔离；缺省为 `default`） | `u_alice` |
  | `X-User-Roles` | 可选逗号分隔透传标签（SDK 内核不校验角色，仅原样透传给客户自实现的 `RagProvider` / `SkillProvider` / `AccessController`） | `finance,exec` |
- **标准错误码**：
  - `401`：身份凭证缺失、过期或签名校验失败；
  - `403`：权限不足（如自定义策略禁止自批或审批角色不符）；
  - `404`：会话 / Run / Trace / 审批单 / 工件不存在或非创建者越权访问；
  - `409`：同一会话已有运行中/待审批 Run、或审批单状态冲突/已取消；
  - `410`：审批单已过期，或下载的工作区文件已超过保留期限失效；
  - `413`：会话附件超过 10 MiB 体积上限；
  - `422`：请求体校验失败（如空消息、高危审批未传 `approved`、不支持的附件类型或非法路径）；
  - `429`：自带 Nginx 入口收到同一来源 IP 的过多提交请求；
  - `503`：运行/附件并发名额已满或上游 LLM 处于熔断保护期（附带 `Retry-After`）；外部权限控制器异常时也会返回此状态码；
  - `507`：超出单用户/全局存储配额或磁盘低于低水位保护阈值，已拒绝写入。

---

## 2. 系统与能力发现接口

### 2.1 健康检查
- `GET /api/v1/health`
- 所有存储均检查 `storage`。默认 PostgreSQL 服务还返回原有的 `postgres` 和 `file_store`，自定义存储不报告未检查的组件。
- 默认服务的响应示例
```json
{
  "ok": true,
  "status": "ok",
  "sdk_version": "1.0.0",
  "protocol_version": "1.1",
  "storage": "ok",
  "postgres": "ok",
  "file_store": "ok",
  "mode": "qwen",
  "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
  "model": "qwen3.7-plus",
  "has_api_key": true
}
```

### 2.2 框架与插件元信息（供自定义前端动态适配）
- `GET /api/v1/meta`
- 返回协议版本、已启用客户插件、SSE 事件类型、工具、当前用户可见的 Skills（仅当挂载了 `SkillProvider` 时非空）及工作台文案。以下响应示例来自启用了费用插件的部署。
```json
{
  "sdk_version": "1.0.0",
  "protocol_version": "1.1",
  "extensions": ["enterprise_expense"],
  "sse_events": ["meta", "message_saved", "token", "step_saved", "tool_status", "subagent_status", "approval_required", "done", "cancelled", "error"],
  "app_name": "Agent Runtime",
  "subtitle": "Workspace",
  "plugin_name": "enterprise_expense",
  "welcome_title": "...",
  "welcome_description": "...",
  "quick_prompts": [{"title": "...", "hint": "...", "prompt": "..."}],
  "model_config": {"mode": "qwen", "model": "qwen3.7-plus", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "has_api_key": true},
  "tools": [{"name": "read", "description": "...", "risk_level": "read", "is_subagent": false}],
  "skills": [{"slug": "expense-audit-report", "description": "...", "tags": ["finance"], "resources": []}]
}
```

部署时用 `LLM_API_KEY`、`LLM_BASE_URL` 和 `LLM_MODEL` 配置模型。工作台通过 `model_config` 读取公开配置。

---

## 3. 对话、流式 SSE、中止（Abort）与审批恢复

### 3.1 发起流式对话（SSE）
- `POST /api/v1/chat/sse`
- 请求体：
```json
{
  "thread_id": "th_optional_client_id",
  "message": "查华东区 Q3 差旅超标数据并画一张柱状图",
  "request_id": "req_client_submission_id"
}
```
成功时返回 `200 text/event-stream`。同一会话已有执行中或待审批的 Run 时，提交返回 `409`。客户端应保留会话 ID，收到 `meta` 后保存运行和 Trace ID。连接中断时先查询运行状态，避免再次提交同一条业务消息。

新对话、审批恢复和附件上传在各自并发名额用尽时返回 HTTP `503`，响应头 `Retry-After` 使用秒数。客户端可在该时间后重试原请求。此次拒绝发生在创建运行、保存审批决定或接收附件正文之前。

#### SSE 1.1 事件

按空行分隔事件，解析 `data` 中的 JSON 信封，通过 `type` 和 `payload` 驱动界面。运行状态和最终消息可以从 PostgreSQL 对应的查询接口恢复。

| `type`（事件名） | 触发时机 | `payload` 核心字段 | 是否终态 |
|---|---|---|---|
| `meta` | Run 登记成功后首帧 | `run_id`, `thread_id`, `trace_id`, `mode`, `model` | 否 |
| `message_saved` | 用户消息和所选附件版本已保存，客户端可以清除本次草稿 | `trace_id` | 否 |
| `token` | 当前模型步骤的草稿增量 | `model_step`, `text` | 否 |
| `step_saved` | 带工具调用的模型消息已保存，用完整说明替换该步草稿 | `model_step`, `text`, `tool_calls`（含 `id`、`name`、`is_subagent`） | 否 |
| `tool_status` | 工具开始/结束/暂停/跳过 | `tool`, `tool_call_id`, `is_subagent`, `phase` (`started`/`done`/`paused`/`skipped`), `status`, `args`, `ok`, `truncated`, `ref_id`, `oss_key`, `preview` | 否 |
| `subagent_status` | 只读子 Agent 启动/完成 | `role`, `phase` (`started`/`done`), `goal` / `chars` | 否 |
| `approval_required` | 命中 `HIGH_RISK` 写工具或 `ask_user` 澄清暂停 | `run_id`, `thread_id`, `trace_id`, `interrupts`（票据数组，含 `review_id`, `tool_name`, `summary`；澄清卡片带 `summary.kind="clarification"`, `question`, `options`） | **暂停态**（流关闭，等人工回复/审批或 Abort） |
| `done` | 正常完成 | `run_id`, `thread_id`, `trace_id`, `answer` | **终态** |
| `cancelled` | 收到 Abort 中止并收敛 | `run_id`, `thread_id`, `trace_id` | **终态** |
| `error` | 执行异常 | `error`, `trace_id`, `run_id` | **终态** |

同一 `trace_id` 下，`model_step` 与历史消息的 `metadata.model_step` 对应。重连后按步骤编号合并已保存的说明，保留尚未保存的后续草稿。`done.answer` 仅替换最终草稿。错误和取消提示独立显示。

运行时为每次模型工具调用分配独立的 `tool_call_id`。客户端用它关联 SSE 进度、审批票据和历史回执。审批恢复沿用已保存的编号。若自定义票据没有编号，参考前端只匹配当前步骤中唯一同名且无编号的待确认工具。

工作台按 `step_saved.tool_calls` 建立当前步骤的工具列表，刷新时从历史消息的 `tool_calls` 重建。运行中缺少回执的调用可能还在排队，显示“等待回执”。收到 `started` 后才显示执行中。整批工具都有结果或已跳过后，等待下一步模型输出时显示“生成中”。

实时事件用 `is_subagent` 标识子 Agent。恢复历史时，只有调用 ID 在该条 assistant 消息的 `metadata.subagent_calls` 中才显示为子 Agent。缺少标记的旧消息按普通工具显示，保留原名。

### 3.2 主动中止正在执行或待审批的 Run（Abort）
- `POST /api/v1/chat/abort` → `202 Accepted`
- 请求体（`run_id` 与 `thread_id` 二选一）：
```json
{ "run_id": "run_xxx" }
```
- 响应：`{ "ok": true, "run": { "run_id": "...", "status": "cancelled", ... } }`
- 说明：中止活跃运行后，底层 `agent_runs` 不可逆进入 `cancelled`，旧审批票据无法再恢复该 Run。按 `run_id` 重复调用已完成/已失败/已取消的 Run 时返回其原终态；按 `thread_id` 查询不到活跃 Run 时返回 `404`。

### 3.3 断线或刷新后的状态恢复

- **幂等提交约束**：同一用户在同一会话内只能提交一次相同的 `request_id`（含原运行已结束的情况）。重复提交返回 `409` 且响应头 `Location` 指向原运行；Python SDK 抛出 `RunConflictError(run_id=...)`。发送新消息请生成新的 `request_id`。
- **首帧前断线恢复**：用提交时的 `request_id` 轮询 `GET /api/v1/state?thread_id={tid}&request_id={rid}` 获取 `requested_run_id`；拿到 `run_id` 后查询 `GET /api/v1/runs/{run_id}`（或通过 `GET /api/v1/state?thread_id={tid}` 读取 `active_run` 与 `approvals`）。运行进入终态后，从 `GET /api/v1/threads/{tid}/messages` 加载完整历史。
- **工具超时与写回执核对**：
  - 读工具超时返回 `timeout`；
  - 写工具超时、传输中断或下游返回不确定结果时，错误码为 `write_outcome_unknown` 并立即停止本轮运行（SSE `error`、`run.error_detail` 与 SDK `WriteOutcomeUnknown.op_key` 均保留业务操作 ID）；
  - 写工具已返回但回执编码/落库失败时，错误码为 `write_receipt_error`（SDK 抛出 `WriteReceiptError`），同样停止后续写入并保留操作 ID 供对账；
  - 写工具也可显式返回 `ToolResult(error_code="write_outcome_unknown" | "write_receipt_error", metadata={"op_key": "..."})` 指定下游业务单号（若与 `ctx.op_key` 不同，历史消息会同时记录 `metadata.op_key` 与 `metadata.idempotency_key`）；
  - 用户主动中止时，已派发但尚无回执的写工具会在历史中记为 `write_outcome_unknown` 并保留 `op_key` 供核对。

### 3.4 高危审批与结构化澄清（`ask_user`）

`POST /api/v1/approvals/{review_id}/resume/sse` 同时用于高危写审批（`summary.kind="approval"`）与 `ask_user` 澄清回复（`summary.kind="clarification"`）并返回 SSE。服务端从调用方身份取得操作人 ID，可传 `thread_id` 校验票据归属：

- **高危审批**：必须显式传入 `approved`（`true`/`false`，缺失返回 `422`），可选 `reason` 作为审批备注：
```json
{"approved": true, "thread_id": "th_xxx", "reason": "同意专项审批"}
```
- **结构化澄清（`ask_user`）**：可直接传入 `answer`（也可沿用 `reason`），`approved` 可省略（默认 `true`）；澄清恢复后会跳过提问前生成的旧写操作，交由模型基于用户回答重新决策：
```json
{"answer": "方案 B", "thread_id": "th_xxx"}
```

同一批高危调用按执行顺序逐笔建票，每张票从创建时开始计时。审批被拒或任一写入明确失败后，同批后续普通写入和高风险操作均返回 `previous_write_failed`，不执行也不再建票。只读调用仍可继续，下一次模型返回的调用按新批次处理。写入结果不确定时按 3.3 节终止本轮运行。

同批只处理首个澄清问题。从第一项写入或澄清开始，其余调用延后，由模型根据澄清结果重新决定。跳过的工具只发送一次 `phase=skipped`，`status` 为 `previous_write_failed` 或 `deferred_until_clarification`，历史回执带 `metadata.skipped=true`。

未答复的过期票据由后台回收任务取消对应运行，再提交决定返回 `410`。已完成的调用保留回执。票据的 `decision` 表示审批决定，`consumed_at` 表示实际消费时间，业务结果见工具回执。

已有执行者、重复决定或运行已取消时，服务端在打开事件流前返回 `409`。收到 `approval_required` 时，用下一张票据的 `review_id` 再次审批。收到 `done` 时从 `payload.answer` 读取结果。跨人审批由客户的 `AccessController` 决定。审批人查看创建者的会话可能收到 `404`，应以审批流返回的结果更新卡片。

### 3.5 会话管理、历史消息与 Trace 状态快照
- `GET /api/v1/threads` → 列出当前用户所有非空会话（按创建时间倒序，不含空草稿）。
- `POST /api/v1/threads` → 显式创建会话。
- `GET /api/v1/threads/{thread_id}/messages` → 返回该会话完整 `session_messages`（附带当前用户已保存的 `feedback` 与 `feedback_by_trace`）。
- `GET /api/v1/threads/{thread_id}/feedback` → 查询当前用户在该会话中的助手回复点赞/点踩记录。
- `POST /api/v1/threads/{thread_id}/feedback` → 保存或更新点赞/点踩记录（入 PG `message_feedback` 表，按 `(thread_id, actor_id, trace_id)` 互斥幂等更新），请求体：`{ "trace_id": string, "rating": "up" | "down", "reason"?: string, "msg_id"?: number, "answer_excerpt"?: string }`。
- `DELETE /api/v1/threads/{thread_id}/feedback/{trace_id}` → 取消指定回复的点赞/点踩记录。
- `GET /api/v1/threads/{thread_id}/files` → 列出当前会话工作区文件（含用户上传附件与 Agent `write` 生成的报告，带 `version`、`size_bytes`、`expires_at` 与 `expired` 过期标识；运行中或暂停中会话的文件受保护不标记过期）。
- `POST /api/v1/threads/{thread_id}/files` 接收 `multipart/form-data` 的 `file` 字段。新草稿首次上传前，先调用 `POST /api/v1/threads` 创建会话。同一批附件共用该会话。会话在上传期间被删除时，接口返回 `404`；超出单用户/全局存储配额或磁盘低水位保护时返回 `507`。单文件上限 10 MiB，支持文本、PDF、DOCX、XLSX 和 PNG/JPEG/WebP。原件写入本地文件目录（或自定义 `ObjectStoreProtocol`），可提取的文档文本用于 `read` 分页。PDF 默认和文本模式都附对应的原页图，每次最多两页。使用返回的 next_offset 继续读取，或指定从 1 开始的页码。
- 上传成功后会话即出现在历史列表。上传响应包含 `file.sha256`。HTTP 客户端可直接发送 `{"message":"请核对这张收据","thread_id":"会话 ID","attachment_hashes":{"uploads/receipt.png":"上传返回的 64 位摘要"}}`。Python 调用方通过 `ExecutionContext.attachment_hashes` 传入相同映射。历史消息的 `metadata.attachment_hashes` 保留发送时引用的内容。下载时传 `path` 和 `sha256` 可取指定内容，只传 `path` 则取当前版本。显式删除文件或整个会话会同时删除归档版本。
- 同名文件覆盖时保留被消息引用的版本，并额外保留刚被覆盖的版本供草稿发送。更早且未被引用的草稿随下次覆盖回收。提交已回收版本时，SSE 错误事件和运行查询返回 `error_code=attachment_version_unavailable`。工作台在当前标签页保留正文，刷新后可重新选文件发送。
- 对话内置工具 `read` 按路径默认读取最近一次在消息中发送的版本。传 `version=latest` 读取工作区当前内容，传历史消息中的完整 SHA-256 读取指定版本。
- 内置 `write` 以本次运行最近成功读写的版本为准，尚未读写时沿用消息关联的附件版本。若文件已被替换或删除，工具返回 `version_conflict`。请先用 `read(version="latest")` 核对现有内容。
- `DELETE /api/v1/threads/{thread_id}/files?path={logical_path}` 删除指定工作区文件的所有版本及提取文本。输入框移除草稿时传入 `draft_sha256`，仅清理摘要匹配、未被消息引用且只有一个版本的文件。
- `GET /api/v1/threads/{thread_id}/files/download?path={logical_path}` → 校验会话归属与路径安全后原样下载文件（强制 `Content-Disposition: attachment` + RFC 5987 UTF-8 文件名、`nosniff` 与 `CSP sandbox` 防 Stored XSS）；若文件已超过保留期（且会话无活跃运行）返回 `410`。
- `DELETE /api/v1/threads/{thread_id}` → 若存在活跃 Run 先尝试中止，再级联删除该会话在 PG 中的全部记录（并同步清理工作区的本地原件与提取文本）。
- `GET /api/v1/state?thread_id={tid}&trace_id={tr}` → 严格校验创建者归属（支持按 `thread_id` 或单独按 `trace_id` 查询，非本人记录一律返 `404`），返回单会话 Trace 瀑布图 `spans`、压缩摘要游标 `summary`、`context_budget`、当前 `active_run`、`workspace_files`、审批记录 `approvals` 和近期事件 `events`。
- `GET /api/v1/outputs/{ref_id}?offset=0&limit=4000` → 校验创建者归属与 `artifact:read` 后，分页读取保存在本地目录的大工具输出。

---

## 4. 观测指标与自定义业务路由

- SDK 提供 PostgreSQL Trace 和 stdout JSON 日志，按 `trace_id` 可关联模型与工具步骤。`/metrics` 由接入 Prometheus 的应用入口注册。
- **知识库 / Skills / 业务管理接口**：SDK 底座只提供执行循环、会话与 `SkillProvider` / `RagProvider` 接入协议，不内置任何知识库上传或 Skill 管理 HTTP 路由；客户如需挂载自有业务接口，可通过 `AgentPlugin.routers()` 声明自定义 FastAPI `APIRouter`，或由独立业务服务直接维护。

---

## 5. 最小前端接入示例（TypeScript / Fetch）

> 以下示例中的 `X-*` 身份头仅用于本地演示或直连内部可信网关场景；企业门户接入时应通过登录态 Token / Cookie 由前置网关鉴权后向后端注入可信主体。

```ts
const res = await fetch("/api/v1/chat/sse", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    // 演示环境示例头；生产门户应改由网关验签注入
    "X-User-Id": "u_alice",
    "X-User-Roles": "employee,exec",
  },
  body: JSON.stringify({ thread_id: "th_001", message: "你好" }),
});

if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
const reader = res.body.getReader();
const decoder = new TextDecoder();
let buf = "";
let currentRunId = "";

while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  buf += decoder.decode(value, { stream: true });
  const frames = buf.split("\n\n");
  buf = frames.pop() ?? "";
  for (const frame of frames) {
    const dataLine = frame.split("\n").find((l) => l.startsWith("data:"));
    if (!dataLine) continue;
    const env = JSON.parse(dataLine.slice(5).trim()); // { schema_version, run_id, seq, type, timestamp, payload }
    if (env.type === "meta") currentRunId = env.run_id;
    if (env.type === "token") console.log(env.payload.text);
  }
}

// 随时中止：
// await fetch("/api/v1/chat/abort", { method: "POST", headers: {...}, body: JSON.stringify({ run_id: currentRunId }) });
```
