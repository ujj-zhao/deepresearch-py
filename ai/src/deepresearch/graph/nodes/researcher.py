"""researcher 节点：并发执行计划中的全部 pending 步骤（PRD FR-4/FR-7，P3 并行化）。

对照 Java 版 ResearcherNode.apply()（理解报告 §3.2.3）：
- 认领：原版 4 个 researcher 静态并行，靠精确匹配 assigned_<自己节点名> 防重复认领；
  P3 改为单节点内 asyncio.gather 并发，一次清空所有 pending 步骤。
  不用 Send API 的原因：current_plan 是覆盖通道，多分支各回写完整计划会互相抹掉终态；
  gather 在同一个节点、同一份副本上写，仍是单写者，状态约定不变。
  after_researcher 自循环退化为保险（正常一次跑完，不再有 pending）。
- 检索：原版是「程序化预搜索」——节点内直调 SearchInfoService 拿结构化结果注入消息，
  **不是** LLM 自主 tool-calling（researcher.md 里宣传的 searchFilterTool 原版从未绑定，
  照抄此机制：直调 @tool web_search）。同步工具用 to_thread 包裹，避免阻塞事件循环。
- 消息拼装顺序照抄原版：system 模板 → 任务卡 → 引用格式硬约束 → 预搜索结果。
- PROCESSING 步骤：原版分发给 coder 且要求所有 research 先终态；
  本移植无 coder，降级为无检索的 LLM 分析（真代码执行延后）。
- 值语义（本课最隐蔽的坑）：state["current_plan"] 是活对象，必须**先深拷贝再修改**，
  pending 筛选也必须基于副本；原地改会污染 state、违反"节点只返回增量"的契约。
- 错误处理：LLM 失败 → 步骤标 failed + "ERROR: " 前缀写回，**不抛异常**（PRD FR-7，
  对应原版 StateUtil.handleStepError）。try/except 必须在 _run_step 内部消化，
  绝不冒到 gather——否则一步失败会丢掉其他步已完成的结果。
- 顺序确定性：gather 返回顺序 = 入参顺序，三个累加通道按步骤顺序展平，
  跨运行结果稳定（不按完成顺序收集，否则引用来源顺序会漂移）。
"""

import asyncio
import logging
from copy import deepcopy
from datetime import date
from functools import lru_cache
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from deepresearch.core.config import settings
from deepresearch.core.llm import get_model
from deepresearch.core.tooling import web_search
from deepresearch.domain.plan import ResearchStep
from deepresearch.domain.state import ResearchState
from deepresearch.service import knowledge as kb

# prompts/ 在 ai/ 根下：nodes -> graph -> deepresearch -> src -> ai（与 planner 一致）
PROMPTS_DIR = Path(__file__).resolve().parents[4] / "prompts"

# 原版从未替换 {{ locale }}（报告第 6 节指出的 bug），移植时显式定为中文（与 planner 一致）
_LOCALE = "zh-CN"

# 原版 ResearcherNode L128-130 的引用格式硬约束，原文照抄
_CITATION_RULE = (
    "IMPORTANT: DO NOT include inline citations in the text. Instead, track all sources "
    "and include a References section at the end using link reference format. "
    "Include an empty line between each citation for better readability. "
    "Use this format for each reference:\n- [Source Title](URL)\n- [Source Title](URL)"
)

logger = logging.getLogger(__name__)


@lru_cache
def _load_template() -> str:
    """只缓存原始模板文件内容；渲染结果绝不进缓存（见 _build_system_prompt）。"""
    return (PROMPTS_DIR / "researcher.md").read_text(encoding="utf-8")


def _build_system_prompt() -> str:
    """渲染模板：CURRENT_TIME 必须每次现取，放进 lru_cache 会把日期冻结在首次调用那天。"""
    return (
        _load_template()
        .replace("{{ CURRENT_TIME }}", date.today().isoformat())
        .replace("{{ locale }}", _LOCALE)
    )


def _build_task_message(step: ResearchStep) -> str:
    """任务卡（原版 buildTaskPrompt L225-238 的格式）。"""
    return f"# Current Task\n\n## Title\n\n{step.title}\n\n## Description\n\n{step.description}"


def _build_search_message(results: list[dict]) -> str:
    """预搜索结果注入（原版格式含"权重"行；M1 mock 无 weight 字段，暂缺该行）。"""
    blocks = [f"标题: {r['title']}\n内容: {r['content']}\nurl: {r['url']}" for r in results]
    return "以下是搜索结果：\n\n" + "\n\n".join(blocks)


def _extract_text(response) -> str:
    """把 LLM 回复压成纯文本。DeepSeek 恒返回 str；内容块列表是防御性兜底。

    纯 CPU 字符串处理，无 await 点，保持同步函数。
    """
    content = response.content
    if isinstance(content, str):
        return content
    parts = [b.get("text", "") if isinstance(b, dict) else str(b) for b in content]
    return "\n".join(p for p in parts if p)


async def _kb_results_safe(query: str) -> list[dict]:
    """KB 路：失败降级为空（ES 可选基建），成功则适配成 web_search 契约。

    契约适配是边界职责：hybrid_search 返回 {id, score, content, source, seq}，
    消息注入/site_information/reporter 引用认的是 {title, url, content}，两头都不改。
    url 用 kb://{chunk_id}：本地文档无 http 地址，此约定让报告引用可溯源到 chunk。
    """
    try:
        hits = await kb.hybrid_search(query, top_k=settings.KB_TOP_K)
    except Exception as e:
        logger.warning(f"KB 检索降级为纯 web: {e}")
        return []
    return [
        {
            "title": f"[KB] {h['source']} #{h['seq']}",
            "url": f"kb://{h['id']}",
            "content": h["content"],
        }
        for h in hits
    ]


async def _run_step(
    step: ResearchStep, sem: asyncio.Semaphore
) -> tuple[ResearchStep, list[dict], str]:
    """执行单个步骤：预搜索 → LLM → 写终态。step 必须来自节点 deepcopy 后的副本。

    异常在本函数内部消化成 failed（FR-7），绝不冒到 gather；
    信号量包住"检索 + 模型调用"整段，只包模型会让检索瞬间突破并发上限。
    """
    messages: list = [
        SystemMessage(content=_build_system_prompt()),
        HumanMessage(content=_build_task_message(step)),
        HumanMessage(content=_CITATION_RULE),
    ]
    site_information: list[dict] = []
    async with sem:
        try:
            # 程序化预搜索：仅 research 且需要联网时（processing / 免搜步骤走纯 LLM 分析）
            if step.step_type == "research" and step.need_web_search:
                query = f"{step.title} {step.description}"
                web_result, kb_result = await asyncio.gather(
                    asyncio.to_thread(web_search.invoke, {"query": query}),
                    _kb_results_safe(query),
                )
                site_information = web_result + kb_result
                if site_information:
                    messages.append(HumanMessage(content=_build_search_message(site_information)))

            # LLM 调用与检索分支平级：免搜/processing 步骤同样要执行
            text = _extract_text(await get_model("researcher").ainvoke(messages))
            step.execution_status = "completed"
        except Exception as e:  # 单步失败不中断整图（FR-7），对应原版 handleStepError
            step.execution_status = "failed"
            text = f"ERROR: {e}"

    step.execution_result = text
    return step, site_information, text


async def researcher(state: ResearchState) -> dict:
    """研究节点：一次并发执行全部 pending 步骤，返回增量更新。

    返回值契约（LangGraph 按 reducer 合并进全局 state）：
    - current_plan: 深拷贝后写回全部步骤终态的**完整**计划对象（覆盖通道）
    - research_results: 各步骤结果，按计划步骤顺序（累加通道）
    - site_information: 各步骤预搜索来源，按步骤顺序展平（累加通道）
    - messages: 各步骤研究全文的 AIMessage（累加通道，供 reporter/调试消费）
    无 pending 步骤（或无计划）→ 返回 {}，条件边据此路由到 reporter。
    """
    plan = state.get("current_plan")
    if plan is None:
        return {}
    if not any(s.execution_status == "pending" for s in plan.steps):
        return {}  # 全部步骤已终态：本轮无事可做，交给条件边离开自循环

    # 先拷贝再修改：pending 筛选也必须基于副本，否则 _run_step 原地改的是 state 活对象
    plan = deepcopy(plan)
    pending = [s for s in plan.steps if s.execution_status == "pending"]

    # 每次调用新建信号量：限流保护下游模型服务（对齐 Java 版 4 个 researcher 实例）
    sem = asyncio.Semaphore(settings.RESEARCH_CONCURRENCY)
    # gather 保序：outcomes 顺序 = pending 顺序 = 计划步骤顺序，无需按 index 回填
    # （step 就是副本里的对象，_run_step 已原地写好终态）
    outcomes = await asyncio.gather(*[_run_step(s, sem) for s in pending])

    return {
        "current_plan": plan,
        "research_results": [
            {"title": s.title, "status": s.execution_status, "content": text}
            for s, _, text in outcomes
        ],
        "site_information": [r for _, sites, _ in outcomes for r in sites],
        "messages": [AIMessage(content=text) for _, _, text in outcomes],
    }
