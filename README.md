# Agent Runtime

Agent Runtime 是面向客户应用的 Python SDK。运行时负责多轮对话、上下文预算、工具执行和人工审批。费用助手展示了客户团队如何接入 BI、差旅制度和 OA。React 工作台和客户门户可以使用同一套 HTTP / SSE 接口。[后端架构](docs/ARCHITECTURE.md) · [HTTP / SSE 接口](docs/API.md)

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

### 从旧版升级

先在旧版完成或取消所有运行和待审批任务，再停写并一同备份数据库及附件。按原对象键把附件原件、提取文本和工具输出复制到 `agent-data` 卷，确保容器 UID 65534 能读写。新版首次启动会迁移数据库，移除旧工具回执表和请求指纹。建议先用副本核对历史文件、审批和反馈，以及过期输出的回收，再切换线上流量。共享数据库里由其他应用使用的表和角色应由其所有者维护。

## 试用费用助手

在同一仓库叠加费用客户包的 Compose 配置。

```sh
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml up -d --build
```

在工作台输入“查华东区 Q3 差旅超标明细，结合最新报销制度帮我发起专项审批”。费用插件注册 BI 查询、制度检索、只读子 Agent 和高危工具 `submit_approval`。同意后可查看示例 OA 回执，并用 Trace ID 检查工具耗时。[费用客户包](examples/enterprise_expense/)

同一条命令也会启动 Prometheus、Loki 和 Grafana。用刚才审批的 Trace ID 可以查看这笔业务的日志与耗时。[查询指标、日志和审批瀑布图](examples/enterprise_expense/README.md)

## 在 Python 中使用

Python 3.10 及以上可执行 `python -m pip install -e ./backend`。准备 PostgreSQL 数据库，导出 `PG_DSN` 和 `LLM_API_KEY`。本地文件目录由 `AGENT_DATA_DIR` 指定，默认使用当前目录的 `.agent_data/`。需要解析办公文档、图片或 PDF 视觉页时，安装 `python -m pip install -e "./backend[docs]"`。HTTP 服务镜像已经安装服务端和文档解析依赖。[依赖清单](backend/pyproject.toml)

```python
import asyncio
from agent_runtime import AgentRuntimeApp, AuthScope, PgOssStore

async def main():
    store = PgOssStore()
    store.bootstrap()
    app = AgentRuntimeApp(store=store)
    try:
        result = await app.run_turn("帮我梳理待办清单", scope=AuthScope("u_alice"))
        print(result.get("final_answer"))
    finally:
        await app.compactor.drain()

asyncio.run(main())
```

客户包可以通过 `AgentRuntimeApp(extensions=[...])` 或 HTTP 服务的 `AGENT_EXTENSIONS=module:Symbol` 加载。直接嵌入 SDK 时，通过 `app.bootstrap_extensions()` 初始化客户表。工具用 `@tool` 声明参数和风险级别，写工具将 `ctx.op_key` 交给下游业务系统去重。同一会话有执行中或待审批的运行时，再次提交会收到冲突；客户端可以查询现有运行并恢复显示。

| 扩展需求 | 客户接入点 |
| --- | --- |
| 知识库和操作规程 | `RagProvider.retrieve` 为 `search_knowledge` 提供检索结果。`SkillProvider` 提供技能目录、正文及资源。两者都收到当前身份，可按文档权限过滤结果。 |
| 统一登录和授权 | 用 `AGENT_IDENTITY_RESOLVER` 和 `AGENT_ACCESS_CONTROLLER` 加载客户实现。默认解析器读取 `X-User-Id`，缺省为 `default`，默认审批权限限于创建者。对接门户时由可信网关或身份解析器验证用户。 |
| 自定义文件解析 | 通过 `document_parser` 接入客户的文档解析器。上传、下载和文件元数据仍由工作区接口管理。 |
| 观测系统 | SDK 通过 `obs` 注入，HTTP 应用通过 `create_app(observability=...)` 注入。运行时默认向 stdout 输出 JSON 事件，并将 span 写入 PostgreSQL。 |

## 开发与验证

后端测试使用独立测试数据库和临时文件目录。夹具默认创建并清空 `agent_runtime_test`，可通过 `AGENT_TEST_DB` 改用其他测试库。连接用户需要创建测试数据库的权限。[测试夹具](backend/tests/_pg_harness.py)

```sh
docker compose exec -T backend python -m unittest discover -s /app/backend/tests -v
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml run --rm --no-deps -v ./examples/enterprise_expense/tests:/opt/expense-tests:ro backend python -m unittest discover -s /opt/expense-tests -v
```

在 `frontend/` 安装依赖后执行 `npm test` 和 `npm run build` 验证工作台。[前端](frontend/)
