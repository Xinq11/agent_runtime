# Minimal Plugin 极简二开模板

零 Prometheus / Loki / 自定义建表依赖，仅演示如何用最少代码向 `agent_runtime` 接入业务工具。

## 1. Python SDK 直接使用

```python
import asyncio
from agent_runtime import AgentRuntimeApp
from minimal_plugin import MinimalPlugin

app = AgentRuntimeApp(extensions=[MinimalPlugin()])
result = asyncio.run(app.run_turn("帮我查一下订单 ORD-2026001 的状态"))
print(result["final_answer"])
```

## 2. 挂载到标准 HTTP/SSE 服务

安装该插件包后，在环境变量中指定插件入口即可：

```sh
pip install -e examples/minimal_plugin
AGENT_EXTENSIONS=minimal_plugin:MinimalPlugin uvicorn agent_runtime.api.main:app --port 8000
```
