"""coordinator 节点：意图分诊（P4，对照 Java 原版 CoordinatorNode）。

一次便宜的 LLM 小调用把输入分成 chat / research：
- chat：同一次调用生成直答写 final_report，条件边直连 END（全程 1 次调用，零研究成本）
- research：只写 intent，handoff 给 planner
降级语义（fail-open）：LLM 异常 / 解析空结果一律放行 research——
宁可多花研究成本，不可把真研究问题误杀成寒暄；闸门不能成为全图单点（FR-7 同款哲学）。
"""

import logging
from datetime import date
from functools import lru_cache
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from deepresearch.core.llm import get_model
from deepresearch.domain.state import ResearchState
from deepresearch.service.schemas import CoordinatorDecision

# prompts/ 在 ai/ 根下：nodes -> graph -> deepresearch -> src -> ai
PROMPTS_DIR = Path(__file__).resolve().parents[4] / "prompts"

logger = logging.getLogger(__name__)


@lru_cache
def _load_template() -> str:
    """只缓存原始模板文件内容；渲染结果绝不进缓存（见 _build_system_prompt）。"""
    return (PROMPTS_DIR / "coordinator.md").read_text(encoding="utf-8")


def _build_system_prompt() -> str:
    """渲染模板：CURRENT_TIME 必须每次现取，放进 lru_cache 会把日期冻结在首次调用那天。"""
    return _load_template().replace("{{ CURRENT_TIME }}", date.today().isoformat())


def coordinator(state: ResearchState) -> dict:
    """意图分诊：chat 写 intent + final_report 直答；research / 降级只写 intent。"""
    messages = [
        SystemMessage(content=_build_system_prompt()),
        HumanMessage(content=state.get("query", "")),
    ]
    try:
        llm = get_model("coordinator").with_structured_output(
            CoordinatorDecision, method="function_calling"
        )
        resp = llm.invoke(messages)
    except Exception as e:
        logger.warning(f"coordinator 分类失败，fail-open 放行 research: {e}")
        return {"intent": "research"}
    if resp is None or resp.intent == "research":
        # 空解析结果（偶发空 tool_calls，planner 同款坑）按分类失败处理，放行研究
        return {"intent": "research"}
    return {"intent": "chat", "final_report": resp.reply}
