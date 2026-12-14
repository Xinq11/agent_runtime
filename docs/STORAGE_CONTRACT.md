# 可插拔存储契约接入指南（`StorageProtocol` & `ObjectStoreProtocol`）

从 2.0 起，核心包 `agent-runtime` 只直接依赖 `httpx`。传入自定义 `StorageProtocol` 时无需安装数据库驱动或配置 `PG_DSN`。省略 `store=` 时，SDK 使用官方参考实现 `PgOssStore`（PostgreSQL + 本地文件目录 `LocalFileStore`）。

使用 `PgOssStore` 或只替换文件存储时，请安装 `python -m pip install "agent-runtime[postgres]"`。HTTP 服务使用默认存储时安装 `agent-runtime[postgres,server]`。注入自定义存储时只需 `agent-runtime[server]`，按需增加 `docs`。

```python
from agent_runtime.api.main import create_app

app = create_app(store=my_store)
```

服务启动时会调用接口中的 `bootstrap()`，并负责运行恢复和周期清理。注入存储的连接池由宿主打开和关闭。默认 PostgreSQL 连接池由服务管理。

---

## 方式一：保留 PostgreSQL，仅替换对象存储（推荐，7 个方法）

多副本集群部署时，元数据继续使用默认 `PgOssStore`，只需实现 [`ObjectStoreProtocol`](../backend/agent_runtime/framework/core/storage.py) 即可将工作区文件与工具外溢输出切到 S3 / OSS / MinIO：

```python
from agent_runtime import AgentRuntimeApp, ObjectStoreProtocol, PgOssStore

class S3ObjectStore:
    def check_available(self) -> None: ...
    def check_disk_space(self, incoming_bytes: int = 0) -> None:
        # 云对象存储无本地磁盘低水位限制，可留空
        return None
    def put_bytes(self, key: str, data: bytes) -> None: ...
    def put_text(self, key: str, text: str) -> None: ...
    def get_bytes(self, key: str) -> bytes: ...
    def get_text(self, key: str) -> str: ...
    def delete_object(self, key: str) -> None: ...  # 必须幂等：key 不存在时不报错

oss: ObjectStoreProtocol = S3ObjectStore(...)
store = PgOssStore(dsn="...", oss=oss)
runtime = AgentRuntimeApp(store=store)
```

---

## 方式二：完全替换存储层（实现 `StorageProtocol`）

[`StorageProtocol`](../backend/agent_runtime/framework/core/storage.py) 由 5 个领域子协议组合而成：

| 子协议 | 覆盖职责 | 关键并发 / 事务 / 幂等不变量 |
| --- | --- | --- |
| `SessionStorageProtocol` | 会话归属、消息、增量摘要、反馈、Trace/Span | `own_thread` 跨用户必须抛 `LookupError`；`save_turn_messages(step_key=...)` 幂等去重；`save_summary_if_current` 必须基于 `expected_cursor` 原子 CAS；`delete_thread` 必须与待删 blob 队列原子落库 |
| `RunStorageProtocol` | Run 生命周期、心跳、陈旧 Run 回收、写分发记录 | `create_run` 必须原子保证**单会话最多 1 个活跃（`running`/`paused`）Run**，冲突返回 `(False, reason)`，会话不存在或跨用户归属错误抛 `LookupError`；`transition_run_status` 必须按 `expected` 元组原子 CAS |
| `ApprovalStorageProtocol` | 高危审批与澄清暂停/恢复状态机 | `get_or_create_approval` 按 `op_key` 幂等；`acquire_approval_execution` 必须原子保证最多 1 个 worker 接管（冲突抛 `RunStateError`）；`consume_approval` 保证单次消费 |
| `ArtifactStorageProtocol` | 工具输出外溢分页、工作区多版本文件 | `write_workspace_binary` 必须跨会话串行校验用户/全局配额（防并发穿透）且覆盖写入不重复计费；`read_workspace_bytes` 读取历史 `sha256` 版本时必须持有共享锁防止被并发 GC 抢删；空闲过期文件返回 `file_expired`，运行中/暂停中会话受保护 |
| `ReclamationStorageProtocol` | 定时分批回收与失败重试 | `reclaim_expired_data(batch_size=...)` 分批回收过期工具输出、工作区文件、历史版本、待删队列与历史记录；永不回收活跃（`running`/`paused`）会话文件；失败物理删除入队退避重试、防饿死 |

自定义存储还需满足以下约定。

- `record_turn_start(..., model_text=...)` 分开保存原文与模型输入。`list_messages` 返回原文，`list_context_messages` 使用模型输入，包括空字符串。`has_user_message(thread_id, trace_id)` 直接查询消息，清理 Trace 后结果不变。
- `list_turn_messages` 按时间顺序返回本轮消息，保留模型步数、Token 用量和工具回执元数据，供审批恢复使用。
- `write_workspace_file` 和 `write_workspace_binary` 收到 `expected_sha256` 时，在写事务内锁定当前文件并对比摘要。文件消失或内容不符时抛出 `WorkspaceVersionConflict`，保留现有内容。
- `reclaim_expired_data` 先取消已过期且尚未答复的暂停运行。已提交决定、等待接管的运行继续保留。

> **纯 SDK 模式定时维护说明**：运行 HTTP 服务（`api/main.py`）时，`lifespan` 会按 `AGENT_GC_INTERVAL_SEC` 自动后台调度 `store.reclaim_expired_data()`；若作为纯 Python SDK 嵌入自有服务，请由宿主进程通过定时任务或 Cron 周期调用 `store.reclaim_expired_data(batch_size=100)`。

---

## 静态类型检查与可复用契约测试

### 1. 静态类型检查（`mypy`）

安装开发依赖后运行：

```sh
cd backend
python -m pip install -e ".[postgres,server,docs,dev]"
python -m mypy agent_runtime
```

在客户代码中声明如下类型断言，即可在 CI 阶段捕获签名漂移：

```python
from typing import TYPE_CHECKING
from agent_runtime import StorageProtocol

if TYPE_CHECKING:
    _check: StorageProtocol = MyCustomStore(...)
```

### 2. 复用内置契约测试套件

SDK 直接内置了可复用的 `unittest` 契约测试 Mixin（[`agent_runtime.testing`](../backend/agent_runtime/testing/storage_contract.py)），涵盖协议签名核验、跨用户隔离、消息幂等、摘要 CAS、单活跃 Run 互斥、审批单次接管与消费、文件版本读写与工具输出分页隔离：

```python
import unittest
from agent_runtime.testing import ObjectStoreContractTestMixin, StorageContractTestMixin

class TestMyObjectStore(ObjectStoreContractTestMixin, unittest.TestCase):
    def make_object_store(self):
        return S3ObjectStore(...)

class TestMyCustomStore(StorageContractTestMixin, unittest.TestCase):
    def make_store(self):
        return MyCustomStore(...)
```

默认 `PgOssStore` 与 `LocalFileStore` 的契约回归见 [`backend/tests/test_storage_contract.py`](../backend/tests/test_storage_contract.py)。
