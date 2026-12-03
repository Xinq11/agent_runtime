# Agent Runtime HTTP & SSE 接口契约文档（v1）

> 本文档面向**前端工程师与二次开发团队**：本框架的 React 前端仅为官方参考实现，任意自定义前端（React / Vue / 门户 / 小程序 / CLI）均只需对接本文档的 **HTTP + SSE v1 协议**，无需阅读后端代码。
>
> 在线交互式 OpenAPI / Swagger 文档：`http://<host>:8000/docs`（JSON Schema：`http://<host>:8000/openapi.json`）。

---

## 1. 基础约定与身份认证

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
  - `413`：会话附件超过 10 MiB 体积上限；
  - `422`：请求体校验失败（如空消息、不支持的附件类型或非法路径）；
  - `503`：外部/自定义权限控制器异常（fail-closed 拒绝服务）。

---

## 2. 系统与能力发现接口

### 2.1 健康检查
- `GET /api/v1/health`
- 响应示例：
```json
{
  "ok": true,
  "status": "ok",
  "sdk_version": "1.0.0",
  "protocol_version": "1.0",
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
  "protocol_version": "1.0",
  "extensions": ["enterprise_expense"],
  "sse_events": ["meta", "token", "tool_status", "subagent_status", "approval_required", "done", "cancelled", "error"],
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

#### SSE v1 事件

按空行分隔事件，解析 `data` 中的 JSON 信封，通过 `type` 和 `payload` 驱动界面。运行状态和最终消息可以从 PostgreSQL 对应的查询接口恢复。

| `type`（事件名） | 触发时机 | `payload` 核心字段 | 是否终态 |
|---|---|---|---|
| `meta` | Run 登记成功后首帧 | `run_id`, `thread_id`, `trace_id`, `mode`, `model` | 否 |
| `token` | LLM 流式增量文本 | `text` | 否 |
| `tool_status` | 工具开始/结束/暂停 | `tool`, `tool_call_id`, `phase` (`started`/`done`/`paused`), `status`, `args`, `ok`, `truncated`, `ref_id`, `oss_key`, `preview` | 否 |
| `subagent_status` | 只读子 Agent 启动/完成 | `role`, `phase` (`started`/`done`), `goal` / `chars` | 否 |
| `approval_required` | 命中 `HIGH_RISK` 写工具暂停 | `run_id`, `thread_id`, `trace_id`, `interrupts`（审批票据数组，含 `review_id`, `tool_name`, `summary`） | **暂停态**（流关闭，等人工恢复或 Abort） |
| `done` | 正常完成 | `run_id`, `thread_id`, `trace_id`, `answer` | **终态** |
| `cancelled` | 收到 Abort 中止并收敛 | `run_id`, `thread_id`, `trace_id` | **终态** |
| `error` | 执行异常 | `error`, `trace_id`, `run_id` | **终态** |

### 3.2 主动中止正在执行或待审批的 Run（Abort）
- `POST /api/v1/chat/abort` → `202 Accepted`
- 请求体（`run_id` 与 `thread_id` 二选一）：
```json
{ "run_id": "run_xxx" }
```
- 响应：`{ "ok": true, "run": { "run_id": "...", "status": "cancelled", ... } }`
- 说明：中止活跃运行后，底层 `agent_runs` 不可逆进入 `cancelled`，旧审批票据无法再恢复该 Run。按 `run_id` 重复调用已完成/已失败/已取消的 Run 时返回其原终态；按 `thread_id` 查询不到活跃 Run 时返回 `404`。

### 3.3 断线或刷新后的状态恢复

在收到首帧前断线时，使用发送时生成的 `request_id` 查询 `GET /api/v1/state?thread_id={tid}&request_id={rid}`。返回的 `requested_run_id` 对应该用户在此会话的原请求，包含已结束的运行；暂未查到时为 `null`。客户端短暂轮询此查询，避免重复提交。取得 Run ID 后，用 `GET /api/v1/runs/{run_id}` 查询 `status`。只有会话 ID 时，用 `GET /api/v1/state?thread_id={tid}` 查询 `active_run`。运行期间可间隔轮询。进入 `paused` 时从状态快照的 `approvals` 读取待处理票据。运行进入 `completed`、`cancelled` 或 `failed` 后，从 `GET /api/v1/threads/{tid}/messages` 加载已持久化的对话。

### 3.4 高危审批

`POST /api/v1/approvals/{review_id}/resume/sse` 接收决定并返回 SSE。服务端从调用方身份取得审批人 ID。可传 `thread_id` 校验票据归属，`reason` 用于记录审批意见。

```json
{"approved": true, "thread_id": "th_xxx", "reason": "同意专项审批"}
```

已有执行者、重复决定或运行已取消时，服务端在打开事件流前返回 `409`。收到 `approval_required` 时，用下一张票据的 `review_id` 再次审批。收到 `done` 时从 `payload.answer` 读取结果。跨人审批由客户的 `AccessController` 决定。审批人查看创建者的会话可能收到 `404`，应以审批流返回的结果更新卡片。

### 3.5 会话管理、历史消息与 Trace 状态快照
- `GET /api/v1/threads` → 列出当前用户所有非空会话（按创建时间倒序，不含空草稿）。
- `POST /api/v1/threads` → 显式创建会话。
- `GET /api/v1/threads/{thread_id}/messages` → 返回该会话完整 `session_messages`（附带当前用户已保存的 `feedback` 与 `feedback_by_trace`）。
- `GET /api/v1/threads/{thread_id}/feedback` → 查询当前用户在该会话中的助手回复点赞/点踩记录。
- `POST /api/v1/threads/{thread_id}/feedback` → 保存或更新点赞/点踩记录（入 PG `message_feedback` 表，按 `(thread_id, actor_id, trace_id)` 互斥幂等更新），请求体：`{ "trace_id": string, "rating": "up" | "down", "reason"?: string, "msg_id"?: number, "answer_excerpt"?: string }`。
- `DELETE /api/v1/threads/{thread_id}/feedback/{trace_id}` → 取消指定回复的点赞/点踩记录。
- `GET /api/v1/threads/{thread_id}/files` → 列出当前会话工作区文件（含用户上传附件与 Agent `write` 生成的报告，带版本与大小）。
- `POST /api/v1/threads/{thread_id}/files` 接收 `multipart/form-data` 的 `file` 字段。单文件上限 10 MiB，支持文本、PDF、DOCX、XLSX 和 PNG/JPEG/WebP。原件写入本地文件目录，可提取的文档文本用于 `read` 分页。PDF 默认和文本模式都附对应的原页图，每次最多两页。使用返回的 next_offset 继续读取，或指定从 1 开始的页码。
- `DELETE /api/v1/threads/{thread_id}/files?path={logical_path}` 删除指定工作区文件及其提取文本。
- `GET /api/v1/threads/{thread_id}/files/download?path={logical_path}` → 校验会话归属与路径安全后原样下载文件（强制 `Content-Disposition: attachment` + RFC 5987 UTF-8 文件名、`nosniff` 与 `CSP sandbox` 防 Stored XSS）。
- `DELETE /api/v1/threads/{thread_id}` → 若存在活跃 Run 先尝试中止，再级联删除该会话在 PG 中的全部记录（并同步清理工作区的本地原件与提取文本）。
- `GET /api/v1/state?thread_id={tid}&trace_id={tr}` → 严格校验创建者归属（支持按 `thread_id` 或单独按 `trace_id` 查询，非本人记录一律返 `404`），返回单会话 Trace 瀑布图 `spans`、压缩摘要游标 `summary`、`context_budget`、当前 `active_run`、`workspace_files`、审批记录 `approvals` 和近期事件 `events`。
- `GET /api/v1/outputs/{ref_id}?offset=0&limit=4000` → 校验创建者归属与 `artifact:read` 后，分页读取 保存在本地目录的大工具输出。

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
