"""检索工具：阿里云 IQS 联网搜索，由 researcher 节点程序化直调（非 LLM tool-calling）。

对照 Java 原版：ResearcherNode 的「程序化预搜索」（理解报告 3.2.3 节第 4 点）——
SearchInfoService.searchInfo() 拿回结构化结果后，一路拼 UserMessage 注入 LLM，
一路追加进 site_information。本模块移植调用点与返回契约，并接真实引擎：
IQS UnifiedSearch（POST /search/unified），重试 3 次间隔 500ms 对照原版；
IQS 原始 schema（pageItems/link/mainText）止步于本模块边界，
经 _to_contract 翻译成内部契约，换引擎只改适配器（防腐层）。
"""

import asyncio
import logging

import httpx
from langchain_core.tools import tool

from deepresearch.core.config import settings

logger = logging.getLogger(__name__)

# 与消费方（researcher/reporter）约定死的结果键；weight 为信任权重 [-1.0, 1.0]（P4 过滤用）
RESULT_KEYS = ("title", "url", "content", "weight")


def _to_contract(item: dict) -> dict:
    score = item.get("rerankScore")
    return {
        "title": item["title"],
        "url": item["link"],
        # mainText 最长 3000 字符，截断防上下文爆炸（P5 上下文预算的雏形）
        "content": (item.get("mainText") or item.get("snippet") or "")[:1500],
        # rerankScore ∈ [0,1] → weight ∈ [-1,1]（原版信任权重契约）
        "weight": 2 * score - 1 if score is not None else 0.0,
    }


def filter_by_weight(results: list[dict], threshold: float) -> list[dict]:
    """权重闸（P4 信息过滤，对照原版 queryAndFilter）：保留 weight >= threshold。
    """
    return [r for r in results if r.get("weight", 0.0) >= threshold]


@tool
async def web_search(query: str) -> list[dict]:
    """Search the web for a query and return structured results for research.

    每条结果含 title / url / content / weight 四个键（weight 为 [-1.0, 1.0]
    的信任权重，越接近 1 越可信）。无结果或重试耗尽时返回空列表，不抛异常。
    """
    payload = {
        # IQS 硬限制 query ∈ [1, 500] 字符（超长报 InvalidParameter.InvalidStringLength）；
        # title+description 拼出的长任务卡会超限，在引擎边界截断，不泄漏给 researcher
        "query": query[:500],
        "engineType": settings.IQS_ENGINE_TYPE,
        "contents": {
            "mainText": True,
            "markdownText": False,
            "summary": False,
            "rerankScore": True,  # Generic 引擎开启才返回分数，weight 映射依赖它
        },
        "advancedParams": {"numResults": settings.IQS_NUM_RESULTS},
    }
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=settings.IQS_TIMEOUT) as client:
                response = await client.post(
                    settings.IQS_API_URL,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {settings.IQS_API_KEY}",
                        "Content-Type": "application/json",
                    },
                )
                response.raise_for_status()
                return [_to_contract(item) for item in response.json().get("pageItems", [])]
        except httpx.HTTPError as e:
            logger.warning(f"IQS 搜索失败（第 {attempt + 1} 次）: {e}")
            if attempt < 2:
                await asyncio.sleep(0.5)
    return []
