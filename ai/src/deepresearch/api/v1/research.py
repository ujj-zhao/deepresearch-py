"""研究业务端点：发起 / 审批 / 进度查询。

端点保持薄：校验入参（schemas）→ 组 config → 委托 service 层。
SSE 的全部逻辑住在 service/events.py，本文件不碰事件内容。

与 CLI 的对应关系：
    POST /research                  ≈ deepresearch "问题" --review
    POST /research/{id}/feedback    ≈ ask_human 收决定 → Command(resume=...) → 再进循环
    GET  /research/{id}/state       ≈ 断线后"看看那个 thread 怎么样了"
"""

from uuid import uuid4

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from langgraph.types import Command
from loguru import logger

from deepresearch.core.config import settings
from deepresearch.service import runtime
from deepresearch.service.events import research_stream
from deepresearch.service.schemas import FeedbackRequest, ResearchRequest

router = APIRouter(prefix="/research", tags=["research"])


def _config(thread_id: str) -> dict:
    """thread_id 进 configurable 是 LangGraph 硬约定；recursion_limit 对齐 CLI。"""
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": settings.MAX_ITERATIONS}


@router.post("")
async def start_research(body: ResearchRequest) -> StreamingResponse:
    """发起研究：SSE 流式返回进度；auto_accept_plan=False 时流停在 interrupt 事件。"""
    graph = runtime.get_graph()
    thread_id = uuid4().hex  # 服务端生成，经 start 事件回带（对照 CLI 打印 thread_id）
    graph_input = {
        "query": body.query,
        "max_step_num": body.max_step_num or settings.MAX_STEP_NUM,
        "auto_accept_plan": body.auto_accept_plan,
        "messages": [],
    }
    logger.info(f"start_research: {graph_input}")
    return StreamingResponse(
        research_stream(graph, graph_input, _config(thread_id), thread_id),
        media_type="text/event-stream",
    )


@router.post("/{thread_id}/feedback")
async def submit_feedback(thread_id: str, body: FeedbackRequest) -> StreamingResponse:
    """提交审批决定并续流（驳回会再次停在 interrupt，与 CLI 循环行为一致）。

    无暂停点时直接 409：否则 Command(resume=...) 会静默跑出一个"done"，
    客户端以为审批生效，实际什么都没发生。
    """
    graph = runtime.get_graph()
    config = _config(thread_id)
    snapshot = await graph.aget_state(config)
    if not snapshot.next:
        raise HTTPException(status_code=409, detail="该 thread 没有待审批的计划")
    resume_value = {"accept": body.accept, "feedback": body.feedback}
    return StreamingResponse(
        research_stream(graph, Command(resume=resume_value), config, thread_id),
        media_type="text/event-stream",
    )


@router.get("/{thread_id}/state")
async def research_state(thread_id: str) -> dict:
    """只读进度（断线重连场景）：next 非空 = 停在人审，附审批 payload。"""
    graph = runtime.get_graph()
    # 异步 checkpointer（AsyncSqliteSaver）只能走 async 接口
    snapshot = await graph.aget_state(_config(thread_id))
    interrupts = snapshot.tasks[0].interrupts if snapshot.tasks else []
    return {
        "thread_id": thread_id,
        "pending_node": snapshot.next[0] if snapshot.next else None,
        "plan": interrupts[0].value if interrupts else None,
        "final_report": (snapshot.values or {}).get("final_report"),
    }
