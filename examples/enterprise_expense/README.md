# 费用助手与运行观测

费用客户包同时注册差旅业务工具、审批和观测适配器。SDK 默认使用 PostgreSQL 保存 Trace，向 stdout 写入 JSON 日志。示例后端通过 `create_app(observability=...)` 接入同一条运行事件流。

从仓库根目录启动示例。Compose 会按覆盖文件重建后端，并挂载示例的数据源和看板。

```sh
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml up --build -d
```

1. 在 [Studio](http://localhost:8080) 输入“查华东区 Q3 差旅超标明细，并发起专项审批”，在审批卡片同意提交后查看 OA 回执，从右侧详情复制 Trace ID。
2. 在 [Prometheus](http://localhost:9090) 查询 `up{job="agent-runtime"}`，预期为 1。分别查询 `agent_tool_calls_total{tool="bi_query",status="ok"}` 和 `agent_tool_calls_total{tool="submit_approval",status="ok"}`，核对两次业务操作。
3. 在 [Grafana Explore](http://localhost:3000/explore) 选择 Loki，输入 `{service_name="agent-runtime"} | json | trace_id="替换成实际 Trace ID"` 查看本次运行的事件。
4. 在 [AR 看板](http://localhost:3000/d/agent-runtime-overview) 选择同一个 Trace，核对工具步骤和耗时。

Grafana 匿名访问默认拥有查看权限。Compose 通过 `GRAFANA_ADMIN_PASSWORD` 和 `GRAFANA_PG_PASSWORD` 配置管理员和只读数据源凭据。示例后端启动时为后者授予读取 Trace 表的权限。

停止这一套部署并保留数据卷：

```sh
docker compose -f docker-compose.yml -f examples/enterprise_expense/compose.yml down
```
