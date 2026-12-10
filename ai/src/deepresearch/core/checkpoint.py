"""检查点工厂：checkpointer 选型的唯一出口（P2 起步 → P4 换 Postgres 只改本文件）。

interrupt() 必须配 checkpointer（架构文档 §14.4）：暂停时的黑板快照要有地方存，
恢复才有的读。调用方约定：
- path 为空 → MemorySaver：进程内字典，测试用，进程退出即丢；
- path 给定 → AsyncSqliteSaver：单文件持久化，CLI 跨进程 --resume 靠它。

执行模型的硬约束（实测踩坑）：同步 SqliteSaver 在 async 执行下直接报
"The SqliteSaver does not support async methods"。
P3 起 researcher 为 async 节点，CLI（ainvoke）与 FastAPI（astream）统一异步执行，
故只保留异步工厂，两个入口都用 async with 管连接生命周期。
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import aiosqlite
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from deepresearch.domain.plan import ResearchPlan

# 黑板里存的是 Pydantic 的 ResearchPlan 对象，msgpack 反序列化需要显式登记，
# 否则运行期告警"Deserializing unregistered type ... will be blocked in a future version"
_SERDE = JsonPlusSerializer(allowed_msgpack_modules=[ResearchPlan])


@asynccontextmanager
async def get_async_checkpointer(path: str | None = None) -> AsyncGenerator[BaseCheckpointSaver]:
    """异步版工厂：服务端唯一入口，用 async with 管理连接生命周期。

    与 from_conn_string 同构——连接归 lifespan 管，应用退出自动关闭；
    path 为空退化为 MemorySaver（同样支持 async，测试可直接用）。
    """
    if not path:
        yield MemorySaver()
        return

    conn = await aiosqlite.connect(path)
    try:
        yield AsyncSqliteSaver(conn, serde=_SERDE)
    finally:
        await conn.close()
