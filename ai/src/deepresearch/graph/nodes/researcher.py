"""researcher 节点：并发执行计划中的全部 pending 步骤（PRD FR-4/FR-7，P3 并行化）。

对照 Java 版 ResearcherNode.apply()（理解报告 §3.2.3）：
- 认领：原版 4 个 researcher 静态并行，靠精确匹配 assigned_<自己节点名> 防重复认领；
  P3 改为单节点内 asyncio.gather 并发，一次清空所有 pending 步骤。
  不用 Send API 的原因：current_plan 是覆盖通道，多分支各回写完整计划会互相抹掉终态；
  gather 在同一个节点、同一份副本上写，仍是单写者，状态约定不变。
  after_researcher 自循环退化为保险（正常一次跑完，不再有 pending）。
- 检索：原版是「程序化预搜索」——节点内直调 SearchInfoService 拿结构化结果注入消息，
  **不是** LLM 自主 tool-calling（researcher.md 里宣传的 searchFilterTool 原版从未绑定，
  照抄此机制：直调 @tool web_search）。工具为 async（IQS httpx），ainvoke 直 await。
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
- 步骤级反思（P4）：循环在协程内、并行在协程间，两维正交；反思对象是任务卡+本步结论，
  不足用 follow_up_query 补检索重做，REFLECTION_MAX_ATTEMPTS 封顶（原版 waiting_reflecting
  状态机的节点内等价物）；裁判 fail-open，site_information 跨轮累计、kept 判本轮注入。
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
from deepresearch.core.tooling import filter_by_weight, web_search
from deepresearch.domain.plan import ResearchStep
from deepresearch.domain.state import ResearchState
from deepresearch.service import knowledge as kb
from deepresearch.service.schemas import StepReflection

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
    """预搜索结果注入（原版格式含权重行，让 LLM 也知道来源可信度）。"""
    blocks = [
        f"标题: {r['title']}\n内容: {r['content']}\nurl: {r['url']}\n"
        f"权重: {r.get('weight', 0.0):.2f}"  # 缺 weight 显示中性 0.0，与过滤闸同一缺省语义
        for r in results
    ]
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
    """KB 路：决策闸跳过 / 失败降级为空（ES 可选基建），成功则适配成 web_search 契约。

    决策闸（P4）在 hybrid_search 之前：开关关/空库/ES 不可用 → 直接返回，
    省掉嵌入 API 调用（嵌入在 hybrid_search 内部，闸住入口才省得到钱）。
    契约适配是边界职责：hybrid_search 返回 {id, score, content, source, seq}，
    消息注入/site_information/reporter 引用认的是 {title, url, content}，两头都不改。
    url 用 kb://{chunk_id}：本地文档无 http 地址，此约定让报告引用可溯源到 chunk。
    """
    if not await kb.kb_available():
        return []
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
            "weight": 1.0,
        }
        for h in hits
    ]


async def _search_into(
    messages: list, site_information: list[dict], query: str, note: str = ""
) -> None:
    """检索管道：两路 gather → weight 闸 → 记账 + 追加消息。首轮/补检索共用。

    输出参数风格：原地修改传入的两个列表（append/extend，绝不重新赋值）。
    kept 判本轮注入，site_information 是跨轮累计账本，两个语义不混用。
    """
    web_result, kb_result = await asyncio.gather(
        web_search.ainvoke({"query": query}),
        _kb_results_safe(query),
    )
    # 信息过滤（P4，对照原版 queryAndFilter）：两路合并后一把闸，
    # web 逐条按 rerankScore 判，KB 策展信任 weight=1.0 恒过
    merged = web_result + kb_result
    kept = filter_by_weight(merged, settings.SEARCH_WEIGHT_THRESHOLD)
    if len(kept) < len(merged):
        logger.info(
            f"检索过滤: {len(merged)} → {len(kept)}（阈值 {settings.SEARCH_WEIGHT_THRESHOLD}）"
        )
    site_information.extend(kept)
    if kept:
        prefix = f"补检索（缺口：{note}）：\n\n" if note else ""
        messages.append(HumanMessage(content=prefix + _build_search_message(kept)))


@lru_cache
def _load_reflection_template() -> str:
    """反思 prompt 模板（prompts/reflection.md）；只缓存原始内容。"""
    return (PROMPTS_DIR / "reflection.md").read_text(encoding="utf-8")


async def _reflect_safe(step: ResearchStep, text: str) -> StepReflection:
    """步骤级反思：任务卡 + 研究结论 →  sufficiency 判定（只判断不回答）。

    fail-open：异常 / 解析空结果一律视为足够——裁判不能卡死流水线（FR-7 同款哲学）。
    """
    try:
        llm = get_model("reflector").with_structured_output(
            StepReflection, method="function_calling"
        )
        verdict = await llm.ainvoke(
            [
                SystemMessage(content=_load_reflection_template()),
                HumanMessage(content=f"{_build_task_message(step)}\n\n## 研究结果\n\n{text}"),
            ]
        )
    except Exception as e:
        logger.warning(f"反思失败，fail-open 视为足够: {e}")
        return StepReflection(sufficient=True)
    return verdict if verdict is not None else StepReflection(sufficient=True)


async def _run_step(step: ResearchStep, sem: asyncio.Semaphore) -> tuple[ResearchStep, list[dict]]:
    """执行单个步骤：预搜索 → LLM → 反思（不足补检索重做，有界）→ 写终态。

    step 必须来自节点 deepcopy 后的副本；异常在本函数内部消化成 failed（FR-7），
    绝不冒到 gather；信号量包住"检索 + 研究 + 反思"整段。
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
            searchable = step.step_type == "research" and step.need_web_search
            if searchable:
                await _search_into(messages, site_information, f"{step.title} {step.description}")

            # LLM 调用与检索分支平级：免搜/processing 步骤同样要执行
            text = _extract_text(await get_model("researcher").ainvoke(messages))

            # 步骤级反思（P4，对照 reflection.max-attempts）：不足 → 补检索重做；
            # 到上限强制终态（不足也放行，FR-7）；免搜步骤无外部信息可补，不反思
            for _ in range(settings.REFLECTION_MAX_ATTEMPTS):
                if not searchable:
                    break
                verdict = await _reflect_safe(step, text)
                if verdict.sufficient:
                    break
                if not verdict.follow_up_query.strip():
                    logger.warning(f"步骤「{step.title}」不足但未给补检索查询，强制终态")
                    break
                logger.info(f"步骤「{step.title}」不足，补检索: {verdict.follow_up_query}")
                await _search_into(
                    messages, site_information, verdict.follow_up_query, note=verdict.gaps
                )
                text = _extract_text(await get_model("researcher").ainvoke(messages))

            step.execution_status = "completed"
        except Exception as e:  # 单步失败不中断整图（FR-7），对应原版 handleStepError
            step.execution_status = "failed"
            text = f"ERROR: {e}"

    step.execution_result = text
    return step, site_information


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
            {"title": s.title, "status": s.execution_status, "content": s.execution_result}
            for s, _ in outcomes
        ],
        "site_information": [r for _, sites in outcomes for r in sites],
        "messages": [AIMessage(content=s.execution_result) for s, _ in outcomes],
    }
