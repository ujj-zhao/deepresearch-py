"""FastAPI 应用入口。"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from deepresearch.api.v1.router import router as v1_router
from deepresearch.core.checkpoint import get_async_checkpointer
from deepresearch.core.config import settings
from deepresearch.core.es import get_es
from deepresearch.service import runtime


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """启动时编译图单例（checkpointer 在此注入——策略归调用方，见 build.py 约定）。

    必须用异步工厂：graph.astream（async 执行）配同步 SqliteSaver 会直接报
    "The SqliteSaver does not support async methods"（实测）。
    ES 客户端是 lru_cache 单例，退出时显式关连接池（与 kb_smoke 的 finally 同款）。
    """
    async with get_async_checkpointer(settings.CHECKPOINT_DB) as checkpointer:
        runtime.init_graph(checkpointer)
        try:
            yield
        finally:
            await get_es().close()


app = FastAPI(
    title=settings.APP_NAME,
    description="Graph 编排的多智能体深度研究服务（Python 版）",
    version="0.1.0",
    lifespan=lifespan,
)

# 路由聚合：业务接口挂在 /api/v1 前缀下（与 admin 服务前缀保持一致）
app.include_router(v1_router, prefix="/api/v1")


@app.get("/")
def health_check():
    """健康检查。"""
    return {"status": "ok", "service": settings.APP_NAME}
