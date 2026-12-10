"""v1 路由聚合。

已注册：
    POST /api/v1/research                发起研究，SSE 流式
    POST /api/v1/research/{id}/feedback  人工审批（interrupt 恢复），SSE 续流
    GET  /api/v1/research/{id}/state     断线重连查进度
    POST /api/v1/ingest                  知识库文档入库（切分/嵌入/索引）
预留（P4）：
    GET  /api/v1/research/{id}           任务详情 / 报告读取
"""

from fastapi import APIRouter

from deepresearch.api.v1.ingest import router as ingest_router
from deepresearch.api.v1.research import router as research_router

router = APIRouter()
router.include_router(research_router)
router.include_router(ingest_router)



@router.get("/health")
def v1_health():
    """v1 探活。"""
    return {"status": "ok", "version": "v1"}
