# Agent Runtime

Agent Runtime（AR）让你在 Python 服务中运行一个能对话、查资料、调用业务工具的 Agent。你提供模型配置和业务工具，AR 负责执行每一轮对话、保存结果，并在需要人工审批时暂停，收到决定后继续。

仓库包含三部分：**核心 SDK、自带的 React 工作台、费用助手示例**。可以直接部署工作台，也可以让自己的前端通过 HTTP / SSE 接入，或在已有 Python 服务里调用 SDK。

![AR 总体架构：接入方式、核心执行能力、客户系统与数据存储](docs/assets/ar-system.png)

默认部署使用 PostgreSQL 和本地文件卷。费用助手在这套基础上接入 BI、差旅制度、OA 和 Prometheus / Loki / Grafana，展示一个客户应用怎样扩展 SDK。[后端架构](docs/ARCHITECTURE.md) · [HTTP / SSE 接口](docs/API.md)

## 运行单机服务

从仓库根目录复制环境模板，在 `.env` 填写 `LLM_API_KEY`。默认模型为百炼 OpenAI 兼容端点上的 `qwen3.7-plus`。使用自己的兼容服务时，设置 `LLM_BASE_URL` 和 `LLM_MODEL`。重新创建后端容器即可应用新的环境配置。[环境模板](.env.example)

```sh
cp -n .env.example .env
# 编辑 .env 后启动
docker compose up -d --build
```

默认启动 PostgreSQL、后端和前端。PostgreSQL 保存会话、审批、反馈和 Trace。附件原件、提取文本及超长工具输出保存在后端的 `agent-data` 卷。备份一次部署时应同时保留该卷和数据库。

- 在工作台发送消息、查看附件、处理审批。右侧运行详情展示步骤耗时、近期事件和上下文预算。[工作台](http://localhost:8080)
- 接口返回的数据结构和请求体可以在本地查看。[OpenAPI](http://localhost:8000/docs)
- 用 `docker compose logs -f backend` 查看运行事件。已知 Trace ID 时，执行 `docker compose logs --no-log-prefix backend | grep -F '实际的 Trace ID'` 即可关联该次运行的模型和工具事件。历史步骤也可通过 `GET /api/v1/state?trace_id=...` 查询。

## 一条消息在后端怎样执行

收到消息后，后端检查身份、会话状态和并发名额，再把历史消息、附件和可用工具交给模型。模型可以直接回答，也可以调用工具；工具结果会加入上下文，继续下一轮，直到生成回答或达到运行限制。

![对话执行流程：接收请求、调用模型、执行工具与人工审批](docs/assets/ar-request-flow.png)

高风险工具会先生成审批请求，等待用户决定。等待期间释放运行名额；同意后继续执行，拒绝则把拒绝结果交回模型。消息、运行状态和审批记录保存在数据库中，刷新页面后可以重新查询。

前端通过 SSE 接收正文和执行事件。工作台先显示“生成中…”，再随着事件更新回答、工具状态和审批卡片。客户门户也可以使用同一套接口接入。[接口与事件格式](docs/API.md)

## 试用费用助手

在同一仓库叠加费用客户包的 Compose 配置。

```sh
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml up -d --build
```

在工作台输入“查华东区 Q3 差旅超标明细，结合最新报销制度帮我发起专项审批”。费用插件注册 BI 查询、制度检索、只读子 Agent 和高危工具 `submit_approval`。同意后可查看示例 OA 回执，并用 Trace ID 检查工具耗时。[费用客户包](examples/enterprise_expense/)

同一条命令也会启动 Prometheus、Loki 和 Grafana。用刚才审批的 Trace ID 可以查看这笔业务的日志与耗时。[查询指标、日志和审批瀑布图](examples/enterprise_expense/README.md)

## 把 SDK 嵌入已有 Python 服务（可选）

如果你希望在自己的 Python 后端进程里直接调用 Agent，可以按本节接入。通过 Docker 运行工作台或通过 HTTP/SSE 调用 AR 后端时，可以跳过本节。

Python 3.10 及以上可执行 `python -m pip install -e ./backend`。准备 PostgreSQL 数据库，导出 `PG_DSN` 和 `LLM_API_KEY`。本地文件目录由 `AGENT_DATA_DIR` 指定，默认使用当前目录的 `.agent_data/`。需要解析办公文档、图片或 PDF 视觉页时，安装 `python -m pip install -e "./backend[docs]"`。HTTP 服务镜像已经安装服务端和文档解析依赖。[依赖清单](backend/pyproject.toml)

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

直接调用 SDK 时，复用同一个 `AgentRuntimeApp` 实例以共享并发名额。满载时 `run_turn` 和 `resume_approval` 会抛出 `agent_runtime.CapacityExceeded`。同一会话有执行中或待审批的运行时，再次提交会收到冲突。客户端可以查询现有运行并恢复显示。

## 给 Agent 接入自己的业务

最小的扩展就是一个 Python 函数。用 `@tool` 声明用途和风险等级，SDK 会根据函数参数生成模型可调用的工具定义：

```python
from agent_runtime import AgentRuntimeApp, RiskLevel, tool

@tool(risk_level=RiskLevel.READ)
def calculate_total(price: float, quantity: int) -> float:
    """计算商品总价。"""
    return price * quantity

# 在上面的 main() 中，用这一行替换 app 的创建语句。
app = AgentRuntimeApp(store=store, tools=[calculate_total])
```

业务能力多起来后，把它们放进一个 `AgentPlugin`，随客户包一起安装和加载。费用示例就是这种组织方式。

![客户扩展方式：插件提供工具、知识检索、技能、子 Agent、执行钩子和业务接口](docs/assets/ar-extensions.png)

SDK 核心负责会话、模型与工具循环、上下文预算、审批暂停与恢复。客户可以把业务工具、数据源和界面配置放进一个 `AgentPlugin`。工具注册表在 `AgentRuntimeApp` 构造完成时冻结，插件变更在下次创建实例或重启后端时生效。内置的 `read`、`write`、`read_tool_output` 是保留工具名。[插件接口](backend/agent_runtime/framework/core/protocols.py) · [运行时装配](backend/agent_runtime/framework/agent/app.py)

### 哪些能力可以扩展，怎样移除

| 客户要改什么 | 在哪里接入 | 怎样移除或替换 |
| --- | --- | --- |
| BI 查询、OA 提交等业务工具 | 用 `@tool` 定义函数，在插件的 `register_tools()` 中调用 `registry.register(spec)`。单独接一个工具时，也可直接传 `AgentRuntimeApp(tools=[spec])`。 | 从注册列表移除对应工具，或改为注册新实现。费用示例的 `bi_query` 和 `submit_approval` 都走这个入口。[业务工具](examples/enterprise_expense/src/enterprise_expense/tools.py) |
| 企业知识库 | 实现 `RagProvider.retrieve()`，由插件的 `rag_provider()` 返回。SDK 注册 `search_knowledge`，检索实现按传入的 `scope` 过滤文档。 | 更换返回的 provider 即可切换数据源。返回 `None` 即可移除检索工具。 |
| SOP 与技能目录 | 实现 `SkillProvider.list_skills()` 和 `get_skill()`，由 `skill_provider()` 返回。SDK 提供 `list_skills`、`get_skill`，并向模型提供技能目录。 | 更换 provider 可切换 SOP 来源。返回 `None` 可同时移除技能工具和目录注入。[费用示例的两种 provider](examples/enterprise_expense/src/enterprise_expense/providers.py) |
| 只读子 Agent | 在 `subagents()` 返回 `SubAgentProfile`，指定系统提示词和 `allowed_tools`。费用示例的 `bi_analyst` 以 `call_bi_analyst` 暴露给主 Agent。 | 从列表移除对应 profile，或修改它可调用的工具。 |
| 提示词与执行钩子 | 插件的 `system_prompt` 提供业务指令。`middlewares()` 返回 `AgentMiddleware`，可用 `extra_context` 补充上下文、`wrap_tool` 包装工具调用、`after_turn` 处理最终答复。 | 从列表移除对应中间件。需要替换整段系统提示词时，在 Python 构造器显式传 `system_prompt=`。 |
| 附件解析 | 插件的 `document_parser()` 返回解析函数，接收文件名和原始字节，返回 `ParsedDocument`。 | 返回 `None` 后，上传接口使用 SDK 自带的解析器。[上传入口](backend/agent_runtime/api/threads.py) |
| 业务表、HTTP 路由、工作台欢迎页 | 在 `bootstrap_store(store)` 中幂等建表。`routers()` 返回的 FastAPI 路由挂在 `/api/v1` 下。`metadata()` 设置标题、欢迎语和快捷提问。 | 按需实现各钩子。移除路由或元数据后重新启动服务即可生效。业务表的数据生命周期由客户管理。[费用插件](examples/enterprise_expense/src/enterprise_expense/__init__.py) |

多个插件可以一起贡献工具、子 Agent 和中间件，插件名及工具名须唯一。每个实例最多配置一个 RAG provider、一个 Skill provider、一个文档解析器和一份界面元数据。Python 也支持直接传入 `rag_provider=`、`skill_provider=`、`document_parser=`、`subagents=` 和 `middlewares=`。

工具按副作用选择 `RiskLevel.READ`、`WRITE` 或 `HIGH_RISK`。需要人工审批的写入用 `HIGH_RISK`，执行时把注入的 `ctx.op_key` 传给下游做幂等。字典参数使用 JSON 字符串键，如 `amounts: dict[str, float]`。`dict[int, float]` 在注册时会报出工具名和参数名。业务需要整数 ID 时可以把它作为对象字段传入。

### 装上或拔下整个客户包

以仓库现有的费用包为例。在仓库根目录执行以下命令，把 SDK 和客户包安装到同一个 Python 环境。

```sh
python -m pip install -e "./backend[server,docs]" -e ./examples/enterprise_expense
```

在 Python 中，沿用上文已完成 `bootstrap()` 的 `store`，在创建运行时时选择插件。HTTP 服务启动时会自动执行客户的建表钩子，直接嵌入 SDK 时由调用方执行。

```python
from agent_runtime import AgentRuntimeApp
from enterprise_expense import EnterpriseExpensePlugin

app = AgentRuntimeApp(store=store, extensions=[EnterpriseExpensePlugin()])
app.bootstrap_extensions()
assert app.registry.get("bi_query") is not None

# 下一次构造时传空列表，同一数据库可用于默认 SDK。
core = AgentRuntimeApp(store=store, extensions=[])
assert core.registry.get("bi_query") is None
```

HTTP 服务使用默认入口时，`AGENT_EXTENSIONS` 接受逗号分隔的 `模块:符号`。符号可以是插件实例、无参类或无参工厂。准备好上文的 `PG_DSN` 和 `LLM_API_KEY` 后，任选一条命令启动。

```sh
# 加载费用业务插件
AGENT_EXTENSIONS=enterprise_expense:EnterpriseExpensePlugin uvicorn agent_runtime.api.main:app --port 8000

# 停止上一个进程后，用默认 SDK 启动
AGENT_EXTENSIONS=off uvicorn agent_runtime.api.main:app --port 8000
```

访问 `GET /api/v1/meta`，用 `extensions` 确认已加载的插件，用 `tools` 查看当前用户可用的工具。容器部署时，客户包也须安装进后端镜像。仓库的 `with-extension` 构建目标使用 `EXTENSION_DIR` 指定包目录。费用示例的 Compose 使用专用入口 `enterprise_expense.app:app`，它在代码中显式装配费用插件和 PLG。切换前先处理或取消仍依赖该插件的待审批运行。要切回默认部署，使用“运行单机服务”中的基础 Compose 命令。显式传入的 `extensions=[...]` 优先于环境变量。[费用服务入口](examples/enterprise_expense/src/enterprise_expense/app.py) · [镜像构建](backend/Dockerfile)

### 替换模型、鉴权、观测或前端

| 接入点 | 怎么换 | 默认实现 |
| --- | --- | --- |
| 模型 | 兼容 OpenAI 接口的服务可通过 `LLM_BASE_URL`、`LLM_MODEL` 和 `LLM_API_KEY` 配置。自有协议在 Python 中实现 `LLMProvider.generate()`，传给 `AgentRuntimeApp(model=...)`。 | Qwen 的 OpenAI 兼容端点。 |
| 身份与权限 | HTTP 设置 `AGENT_IDENTITY_RESOLVER=模块:符号` 接入登录身份，设置 `AGENT_ACCESS_CONTROLLER=模块:符号` 接入资源授权。Python 嵌入时传 `access_controller=`，并在调用 `run_turn` 时传入用户 `scope`。 | 两个环境变量均可设回 `default`。默认读取 `X-User-Id`，缺省使用默认身份。审批限创建者。接入门户时由可信网关或身份解析器验证用户。 |
| 观测与 PLG | Python 传 `obs=`。HTTP 使用 `create_app(observability=...)`，传入接收 `(store, client)` 的异步上下文管理器。费用服务在这里接入日志推送，并单独挂载 `/metrics`。 | 省略观测参数即使用 PostgreSQL Trace 和 stdout JSON 日志。加载费用业务插件与启用 PLG 是两个独立选择。 |
| 前端 | 客户门户可直接调用聊天和审批恢复的 SSE 接口，通过会话与状态接口恢复历史、查询 Trace。 | 仓库自带 React 工作台。[HTTP / SSE 接口](docs/API.md) |
| 持久化 | Python 构造器接受 `store=`，自定义实现须覆盖运行时使用的会话、事务、审批及文件操作。默认适配器的文件目录可通过 `AGENT_DATA_DIR` 配置。 | 内置 HTTP 入口固定创建 `PgOssStore`，使用 PostgreSQL 和本地文件。仓库提供这一套完整存储实现。[存储适配器](backend/agent_runtime/infra/pg/postgres.py) |

## 部署时怎样控制负载

默认配置适合先跑通服务。上线前根据机器配置和实际请求压测，在 `.env` 调整以下正整数参数，然后重新创建后端容器。

| 配置 | 默认值 | 控制什么 |
| --- | --- | --- |
| `AGENT_MAX_CONCURRENT_RUNS` | 8 | 每个运行时实例同时执行的 Agent 任务数；新对话与审批恢复共用名额。 |
| `AGENT_MAX_CONCURRENT_UPLOADS` | 2 | 每个运行时实例同时处理的附件上传数。 |
| `AGENT_MAX_SYNC_CALLS` | 16 | 每个进程同时执行的同步工具调用数。 |

HTTP 服务的每个 worker 都有自己的运行时实例，增加 worker 会增加总并发。运行或上传名额用完时，对应入口返回 `503` 和 `Retry-After`；查询和停止运行仍可处理。等待人工审批不占运行名额。

同步工具在独立线程池中执行。超时或取消无法强制终止已经运行的同步函数，因此名额会保留到函数实际退出，关闭运行时也会等待这些函数。客户工具访问外部服务时，需要设置连接和读取超时。

自带 Nginx 对新对话、审批恢复和上传共用每个来源 IP 每秒 10 次、突发额度 20 次的限制，超额返回 `429`。直接访问后端时，需要在自己的网关配置限频；Nginx 前还有代理时，应配置可信来源 IP 或在可信代理上限频。[入口配置](frontend/nginx.conf)

## 开发与验证

后端测试使用独立测试数据库和临时文件目录。夹具默认创建并清空 `agent_runtime_test`，可通过 `AGENT_TEST_DB` 改用其他测试库。连接用户需要创建测试数据库的权限。[测试夹具](backend/tests/_pg_harness.py)

```sh
docker compose exec -T backend python -m unittest discover -s /app/backend/tests -v
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml run --rm --no-deps -v ./examples/enterprise_expense/tests:/opt/expense-tests:ro backend python -m unittest discover -s /opt/expense-tests -v
```

在 `frontend/` 安装依赖后执行 `npm test` 和 `npm run build` 验证工作台。[前端](frontend/)
