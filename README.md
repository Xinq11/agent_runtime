# Agent Runtime

Agent Runtime（AR）是一个轻量的 Python Agent 运行时底座：你提供模型配置与业务工具，AR 负责原生异步执行循环、上下文预算压缩、工作区文件解析、高危审批暂停/恢复与全链路 Trace。

仓库包含三部分：**核心 SDK**（`backend/`）、**React 工作台**（`frontend/`）、**示例插件**（极简模板 [minimal_plugin](examples/minimal_plugin/README.md) 与全特性 + PLG 观测包 [enterprise_expense](examples/enterprise_expense/README.md)）。

![AR 总体架构：接入方式、核心执行能力、客户系统与数据存储](docs/assets/ar-system.png)

默认部署仅依赖 PostgreSQL 与本地文件卷，零向量库 / MinIO / 监控栈强依赖。更多设计细节见 [后端架构](docs/ARCHITECTURE.md) · [HTTP / SSE 接口](docs/API.md)。

## 快速启动（单机）

复制环境模板并在 `.env` 填写 `LLM_API_KEY`（默认使用百炼兼容端点 `qwen3.7-plus`，可通过 `LLM_BASE_URL` / `LLM_MODEL` 切换其他 OpenAI 兼容模型）：

```sh
cp -n .env.example .env
docker compose up -d --build
```

默认启动 PostgreSQL、后端与前端：

- **工作台**：[http://localhost:8080](http://localhost:8080)（对话、附件上传、高危审批、右侧 Trace 与上下文预算）
- **接口文档**：[http://localhost:8000/docs](http://localhost:8000/docs)
- **日志排障**：`docker compose logs -f backend`；按 Trace 过滤执行 `docker compose logs --no-log-prefix backend | grep -F '<trace_id>'`，或调用 `GET /api/v1/state?trace_id=...`
- **数据备份**：PostgreSQL 保存会话/审批/反馈/Trace，`agent-data` 卷保存附件与超长工具输出，备份时需同时保留两者。

> 默认服务直接信任 `X-User-Id`，未传时共用 `default` 身份，适合本地试用。多人部署前请接入身份验证，配置 `AGENT_IDENTITY_RESOLVER` 和业务授权策略。若由网关注入身份，请覆盖客户端传入的身份头，并限制后端仅接受网关请求。

## 执行链路与审批机制

![对话执行流程：接收请求、调用模型、执行工具与人工审批](docs/assets/ar-request-flow.png)

1. 收到消息后，后端校验身份、单会话并发约束与运行名额，按模型上下文窗口组装历史消息、附件与工具列表。
2. 连续的只读调用可以并行。遇到写操作，先等前面的读取完成，再按模型给出的顺序执行。
3. 高风险操作逐笔审批，等待时释放并发名额。任一写入明确失败或审批被拒后，跳过同批后续写入，不再创建审批单。只读调用仍可执行。遇到 `ask_user` 时先提问，收到答复后由模型重新决定要做什么。
4. 前端通过统一 SSE v1 协议接收正文与状态事件，自有门户可直接对接同一套接口（见 [API.md](docs/API.md)）。

## 示例插件

仓库提供两套示例，按需选用：

- **[minimal_plugin](examples/minimal_plugin/README.md)**（~40 行，零额外依赖）：二开起步模板，仅演示 `@tool` + `AgentPlugin` 注册。
- **[enterprise_expense](examples/enterprise_expense/README.md)**（企业费用助手）：完整演示 BI 查询、`HIGH_RISK` 幂等审批表、只读子 Agent、`RagProvider`、`SkillProvider` 及外挂 Prometheus / Loki / Grafana 观测栈。

一键体验费用助手与 PLG 观测：

```sh
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml up -d --build
```

在工作台输入「查华东区 Q3 差旅超标明细，结合最新报销制度帮我发起专项审批」，审批通过后可按 Trace ID 在 Prometheus / Loki / Grafana 中核对指标与瀑布图。

## 嵌入已有 Python 服务（SDK）

**从 1.x 升级到 2.0**　使用默认 PostgreSQL 存储时，依赖改为 `agent-runtime[postgres]>=2,<3`。同时运行 HTTP 服务时用 `agent-runtime[postgres,server]>=2,<3`。

Python 3.10+。核心包只直接依赖 `httpx`。已有存储实现时，安装 `agent-runtime`，通过 `AgentRuntimeApp(store=my_store)` 注入 [StorageProtocol](docs/STORAGE_CONTRACT.md) 实现即可。无需安装 PostgreSQL 驱动或设置 `PG_DSN`。

| 使用方式 | 安装命令 |
| --- | --- |
| 嵌入已有服务，自定义存储 | `python -m pip install -e ./backend` |
| 使用官方 PostgreSQL 存储 | `python -m pip install -e "./backend[postgres]"` |
| HTTP/SSE 服务使用自定义存储，调用 `create_app(store=my_store)` | `python -m pip install -e "./backend[server]"` |
| 运行自带 HTTP/SSE 服务，支持文档和图片解析 | `python -m pip install -e "./backend[postgres,server,docs]"` |

`server` 提供 HTTP 服务端依赖，`docs` 提供文档解析依赖。自带服务默认使用 PostgreSQL，Docker 镜像已包含这三组依赖。

以下示例使用 PostgreSQL 和文档解析扩展。请设置 `PG_DSN` 和 `LLM_API_KEY`。文件默认存放在 `.agent_data/`，可用 `AGENT_DATA_DIR` 指定目录。

```sh
python -m pip install -e "./backend[postgres,docs]"
```

```python
import asyncio
from agent_runtime import AgentRuntimeApp, AuthScope, PgOssStore

async def main():
    store = PgOssStore()
    store.open_pool()
    app = None
    try:
        store.bootstrap()
        app = AgentRuntimeApp(store=store)
        result = await app.run_turn("帮我梳理待办清单", scope=AuthScope("u_alice"))
        print(result.get("final_answer"))
    finally:
        try:
            if app is not None:
                await app.shutdown()
        finally:
            store.close_pool()

asyncio.run(main())
```

> 进程内请复用同一个 `AgentRuntimeApp` 实例以共享并发名额；满载或上游熔断时抛出 `CapacityExceeded`，同会话已有运行中/待审批任务时抛出 `RunConflictError`。

## 接入自定义业务

最小扩展是一个 `@tool` 函数（按副作用标记 `READ` / `WRITE` / `HIGH_RISK`，字典参数键须为 `str`）：

```python
from agent_runtime import AgentRuntimeApp, RiskLevel, tool

@tool(risk_level=RiskLevel.READ)
def calculate_total(price: float, quantity: int) -> float:
    """计算商品总价。"""
    return price * quantity

app = AgentRuntimeApp(store=store, tools=[calculate_total])
```

业务能力较多时封装为 `AgentPlugin`（内置 `read` / `write` / `read_tool_output` / `ask_user` 为核心内置工具，注册表在构造完成后冻结；见 [protocols.py](backend/agent_runtime/framework/core/protocols.py) · [app.py](backend/agent_runtime/framework/agent/app.py)）：

![客户扩展方式：插件提供工具、知识检索、技能、子 Agent、执行钩子和业务接口](docs/assets/ar-extensions.png)

### 扩展点一览

| 扩展能力 | 接入方式 | 移除 / 替换 |
| --- | --- | --- |
| 业务工具 | `@tool` + `register_tools()`（或构造器 `tools=`）；高危写操作使用 `ctx.op_key` 做下游幂等 | 从注册列表移除即可（[示例](examples/enterprise_expense/src/enterprise_expense/tools.py)） |
| 知识库（RAG） | 实现 `RagProvider.retrieve()` 并由 `rag_provider()` 返回，自动注册 `search_knowledge` | 返回 `None` 即关闭 |
| 技能目录（Skills） | 实现 `SkillProvider` 并由 `skill_provider()` 返回，自动注册 `list_skills` / `get_skill` | 返回 `None` 即关闭（[示例](examples/enterprise_expense/src/enterprise_expense/providers.py)） |
| 只读子 Agent | `subagents()` 返回 `SubAgentProfile`（如 `bi_analyst` 暴露为 `call_bi_analyst`） | 移除对应 profile |
| 提示词与中间件 | `system_prompt` 与 `middlewares()`（`extra_context` / `wrap_tool` / `after_turn`） | 移除对应中间件或传 `system_prompt=` |
| 附件解析 / 建表 / 路由 / UI | `document_parser()`、`bootstrap_store()`、`routers()`（挂载 `/api/v1`）、`metadata()` | 按需返回 `None` 或空列表 |

多个插件可同时贡献工具、子 Agent 与中间件（名称须唯一）；单个实例最多配置一份 RAG / Skill / 文档解析器 / UI 元数据。

### 插拔整个插件包

```sh
# 1. 安装插件包（任选 minimal_plugin 或 enterprise_expense）
python -m pip install -e "./backend[postgres,server,docs]" -e ./examples/minimal_plugin

# 2. 通过环境变量加载插件（逗号分隔 module:Symbol）
AGENT_EXTENSIONS=minimal_plugin:MinimalPlugin uvicorn agent_runtime.api.main:app --port 8000

# 3. 切回纯净默认 SDK
AGENT_EXTENSIONS=off uvicorn agent_runtime.api.main:app --port 8000
```

访问 `GET /api/v1/meta` 可确认当前 `extensions` 与可用 `tools`。容器构建支持 `with-extension` 目标（`ARG EXTENSION_DIR=...`，见 [backend/Dockerfile](backend/Dockerfile)）。

### 替换基础设施组件

| 组件 | 替换方式 | 默认实现 |
| --- | --- | --- |
| 模型 | 兼容 OpenAI 协议改 `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY`；自定义协议实现 `LLMProvider` 传 `model=` | 百炼 Qwen 兼容端点（`qwen3.7-plus`） |
| 身份与授权 | `AGENT_IDENTITY_RESOLVER` / `AGENT_ACCESS_CONTROLLER`（`module:Symbol`）；SDK 传 `access_controller=` | 读取 `X-User-Id`（缺省 `"default"`），审批限创建者 |
| 观测（PLG） | Python 传 `obs=`；HTTP 通过 `create_app(observability=...)` 挂接 | PG Trace + stdout JSON 日志 |
| 存储 | `AgentRuntimeApp` 或 `create_app` 传入 `store=`（见 [STORAGE_CONTRACT.md](docs/STORAGE_CONTRACT.md)）；支持仅替换 `ObjectStoreProtocol` 或全量替换 `StorageProtocol` | `PgOssStore`（PostgreSQL + 本地文件） |

## 负载控制与故障保护

可在 `.env` 中按机器规格调整以下参数并重启后端容器：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENT_MAX_CONCURRENT_RUNS` | `8` | 单实例并发执行 Run 上限（对话与审批恢复共用，超限返回 `503` + `Retry-After`） |
| `AGENT_MAX_CONCURRENT_UPLOADS` | `2` | 单实例并发附件解析上限 |
| `AGENT_MAX_SYNC_CALLS` | `16` | 单进程同步工具线程池并发上限（同步业务工具请务必设底层网络超时） |
| `AGENT_MAX_TOKENS_PER_RUN` | `200000` | 主、子 Agent 共用的单次运行预算，审批恢复后继续累计。达到预算后要求模型直接给出答复，设 `0` 关闭 |
| `AGENT_LLM_CIRCUIT_FAILURES` | `5` | 上游 LLM 连续 429/5xx/超时失败达到阈值后触发熔断快速失败（设 `0` 可关闭） |
| `AGENT_LLM_CIRCUIT_COOLDOWN_SEC` | `15` | 上游熔断冷却时间（秒），到期后放行探测，成功后自动恢复 |
| `AGENT_MAX_CONCURRENT_COMPACTIONS` | `2` | 后台会话摘要任务全局并发上限 |
| `AGENT_MAX_PENDING_COMPACTIONS` | `32` | 后台会话摘要有界待处理队列上限，超载时延后并在后续轮次触发 |
| `AGENT_MAX_USER_STORAGE_BYTES` | `209715200` (200 MiB) | 单用户工作区文件配额（原件、提取文本及历史版本的字节数，设 `0` 不限；超限返回 `507` / `quota_exceeded`） |
| `AGENT_MAX_TOTAL_STORAGE_BYTES` | `2147483648` (2 GiB) | 全局工作区文件配额（原件、提取文本及历史版本的字节数，设 `0` 不限） |
| `AGENT_MIN_FREE_DISK_BYTES` | `104857600` (100 MiB) | 磁盘低水位保护阈值（字节，剩余空间低于阈值拒绝写入并返回 `507` / `disk_low_water`，设 `0` 关闭） |
| `AGENT_APPROVAL_TTL_SEC` | `3600` | 每张审批或澄清单的有效秒数。到期仍未答复时，后台回收任务会取消暂停的运行 |
| `AGENT_FILE_TTL_DAYS` | `30` | 工作区附件、生成报告及历史版本默认保留天数（到期后对空闲会话标记过期并由后台 GC 回收；**运行中或待恢复会话的文件受保护**；设 `0` 永不过期） |
| `AGENT_TOOL_OUTPUT_TTL_SEC` | `86400` | 临时大工具输出外溢文件保留秒数 |
| `AGENT_TRACE_TTL_DAYS` | `30` | `runtime_traces` / `agent_spans` 轨迹记录保留天数（设 `0` 不清理） |
| `AGENT_RUN_TTL_DAYS` | `0` | 已终结 `agent_runs` 历史记录保留天数（默认 `0` 不清理，按需配置如 `90`） |
| `AGENT_GC_INTERVAL_SEC` | `3600` | 后台定时分批回收周期（秒，设 `0` 关闭；同时重试失败的持久化磁盘删除任务） |
| `AGENT_GC_BATCH_SIZE` | `100` | 单次 GC 回收每类数据的最大批大小 |

> 自带 Nginx（[frontend/nginx.conf](frontend/nginx.conf)）对新对话、审批恢复与上传按源 IP 限频 `10 req/s`（突发 `20`，超额返回 `429`）；直连后端时请在自有网关配置限频。

## 开发与验证

测试默认使用独立库 `agent_runtime_test`（可用 `AGENT_TEST_DB` 指定，绝不触碰主业务库 `agent_runtime`）：

```sh
# 后端全量测试（容器内）
docker compose exec -T backend python -m unittest discover -s /app/backend/tests -v

# 费用示例包测试
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml run --rm --no-deps -v ./examples/enterprise_expense/tests:/opt/expense-tests:ro backend python -m unittest discover -s /opt/expense-tests -v
```

前端在 `frontend/` 目录下执行 `npm test` 和 `npm run build`。[自动检查](.github/workflows/ci.yml)覆盖后端、费用示例及前端，发布 SDK 和镜像前也会运行。
