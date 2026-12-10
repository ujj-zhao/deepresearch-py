"""SSE 事件翻译层：graph.astream 事件流 → SSE 协议文本（M2.5 核心，手写）。

事件协议（`event: <名>\ndata: <json>\n\n`，data 用 ensure_ascii=False）：
    start      {"thread_id"}          流的第一条；断线重连/提交审批全靠它
    node_end   {"node"}               每个超步完成（updates 事件翻译来）
    token      {"node","content"}     LLM token 流（第 4 步才做，见下）
    interrupt  {"thread_id","plan"}   停在人审；流正常结束，等 feedback 端点续
    done       {"final_report"}       正常完成
    error      {"message"}            图内未捕获异常

关键 API 事实（已实测，别重新试错）：
- `graph.astream(input, config, stream_mode=["updates", "messages"])`
  产出 (mode, payload) 元组；只写一种 mode 时不是元组——两种都要，按元组解包；
- updates 的 payload 是 {节点名: 状态增量}；interrupt 表现为 "__interrupt__" 键，
  值是 Interrupt 对象列表，payload 在 .value（就是 human_feedback 的 dict）；
- 终态判断与 CLI 驱动循环同构：astream 耗尽后 graph.get_state(config).next
  非空 = 停在审批（发 interrupt 事件），空 = 完成（发 done）。
  本函数就是 cli.py 主循环的服务端化身——输入换成 astream，输出换成 SSE 行。

第 3 步先只做 start / node_end / interrupt / done / error 五种（粗粒度闭环）；
token 事件在第 4 步接 stream_mode="messages" + 模型开 streaming，别提前耦合进来。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph


def _sse(event: str, data: dict) -> str:
    """SSE 协议行。ensure_ascii=False：payload 里全是中文计划，转义了没法看。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def research_stream(
    graph: CompiledStateGraph, graph_input: dict, config: dict, thread_id: str
) -> AsyncIterator[str]:
    """消费图事件流，逐条 yield SSE 文本行。

    参数即 cli.py 主循环的对应物：graph_input 首轮是输入 dict、
    resume 轮是 Command(resume=...)；thread_id 仅用于 start/interrupt 事件回带。

    注意形态：函数体必须含 yield 才是**异步生成器**——
    纯 async def 返回 coroutine，StreamingResponse 迭代时直接
    TypeError（'coroutine' object is not iterable，骨架期实测踩过）。
    """
    yield _sse("start", {"thread_id": thread_id})
    try:
        async for (mode, payload) in graph.astream(
            graph_input, config, stream_mode=["updates", "messages"]
        ):
            if mode == "updates":
                for node in payload:
                    if node != "__interrupt__":
                        yield _sse("node_end", {"node": node})
            else:  # mode == "messages"：(chunk, metadata)
                chunk, metadata = payload
                text = chunk.content if isinstance(chunk.content, str) else ""
                if text:  # 纯工具调用/元数据 chunk 的 content 为空，跳过
                    yield _sse(
                        "token",
                        {"node": metadata.get("langgraph_node", ""), "content": text},
                    )
    except Exception as e:
        yield _sse("error", {"message": str(e)})
        return

    # AsyncSqliteSaver 禁止主线程同步调用：必须 aget_state（实测 InvalidStateError）
    snapshot = await graph.aget_state(config)
    if snapshot.next:
        yield _sse(
            "interrupt",
            {"thread_id": thread_id, "plan": snapshot.tasks[0].interrupts[0].value},
        )
    else:
        yield _sse("done", {"final_report": (snapshot.values or {}).get("final_report", "")})
