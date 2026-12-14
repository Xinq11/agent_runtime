# Changelog

## [1.0.0] - 2026-12-14

Agent Runtime 首个正式版本，包含 Python SDK、HTTP/SSE 服务和 React 工作台。业务开发者可以直接注册工具、子 Agent 和插件，也可以把运行时嵌入已有的 Python 服务。

### 核心能力

- **对话与工具执行**　支持多步调用、并行读取和顺序写入。写入明确失败或审批被拒后，跳过同批后续写入。
- **审批与澄清**　高风险操作逐笔审批。遇到 `ask_user` 时先提问，收到答复后由模型重新决定下一步。
- **工作台**　通过 HTTP/SSE 1.1 展示流式回答、工具进度、审批和 Trace。刷新后按调用 ID 恢复执行顺序，区分普通工具和子 Agent。
- **上下文与文件**　支持 Token 预算、历史摘要、大结果分页、附件版本、存储配额和过期回收。
- **运行保护**　限制同一会话同时运行的任务数，提供并发控制、模型请求重试和熔断。
- **扩展接口**　支持自定义工具、中间件、身份与权限、知识检索、技能、会话存储和对象存储。

### 安装与部署

核心 SDK 需要 Python 3.10+，只直接依赖 `httpx`。使用自定义存储时可直接注入 `StorageProtocol` 实现。默认存储需要 `postgres` 扩展，HTTP/SSE 服务需要 `server`，文档解析需要 `docs`。

Docker Compose 默认使用 PostgreSQL 16 和本地文件卷。多人使用前请接入身份认证与授权。多副本部署请使用共享文件存储。单独嵌入 SDK 时，由宿主定期调用 `store.reclaim_expired_data()`。工作区文件默认保留 30 天。

### 发布产物

- Python SDK 安装包 `agent_runtime-1.0.0-py3-none-any.whl` 和源码包 `agent_runtime-1.0.0.tar.gz`
- 后端镜像 `ghcr.io/xinq11/agent-runtime-backend:1.0.0`
- 前端镜像 `ghcr.io/xinq11/agent-runtime-frontend:1.0.0`

[快速启动](https://github.com/Xinq11/agent_runtime/blob/v1.0.0/README.md) · [HTTP/SSE 接口](https://github.com/Xinq11/agent_runtime/blob/v1.0.0/docs/API.md) · [存储接入](https://github.com/Xinq11/agent_runtime/blob/v1.0.0/docs/STORAGE_CONTRACT.md)
