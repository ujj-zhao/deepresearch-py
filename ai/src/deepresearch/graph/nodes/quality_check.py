"""quality_check 节点：报告级质检（P4，原版孤儿节点的正确复活）。

读 final_report 判达标（覆盖度/引用/结构），不达标把 gap_queries 转成补研步骤
（pending）写回计划副本，条件边回 researcher 补研 → reporter 重成稿 → 再质检。
有界回环：MAX_QUALITY_ROUNDS 到顶强制放行（原版 research_team 死循环的教训）；
fail-open：裁判异常 / 解析空结果视为达标——质检不能卡死流水线（FR-7 同款哲学）。
强放行逻辑在节点算好写 quality_passed，边只读键（human_feedback 同款先例）。
"""

import logging
from copy import deepcopy
from datetime import date
from functools import lru_cache
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from deepresearch.core.config import settings
from deepresearch.core.llm import get_model
from deepresearch.domain.plan import ResearchStep
from deepresearch.domain.state import ResearchState
from deepresearch.service.schemas import QualityVerdict

# prompts/ 在 ai/ 根下：nodes -> graph -> deepresearch -> src -> ai（与 planner 一致）
PROMPTS_DIR = Path(__file__).resolve().parents[4] / "prompts"

# 原版从未替换 {{ locale }}（报告第 6 节指出的 bug），移植时显式定为中文
_LOCALE = "zh-CN"

logger = logging.getLogger(__name__)


@lru_cache
def _load_template() -> str:
    """只缓存原始模板文件内容；渲染结果绝不进缓存（见 _build_system_prompt）。"""
    return (PROMPTS_DIR / "quality_check.md").read_text(encoding="utf-8")


def _build_system_prompt() -> str:
    """渲染模板：CURRENT_TIME 必须每次现取，放进 lru_cache 会把日期冻结在首次调用那天。"""
    return (
        _load_template()
        .replace("{{ CURRENT_TIME }}", date.today().isoformat())
        .replace("{{ locale }}", _LOCALE)
    )


def _judge_safe(state: ResearchState) -> QualityVerdict:
    """质检判定：研究问题 + 计划 + 报告全文 → verdict。fail-open 视为达标。"""
    plan = state.get("current_plan")
    context = (
        f"## 研究问题\n\n{state.get('query', '')}\n\n"
        f"## 计划标题\n\n{plan.title if plan is not None else '（无计划）'}\n\n"
        f"## 报告全文\n\n{state.get('final_report', '')}"
    )
    try:
        llm = get_model("quality_check").with_structured_output(
            QualityVerdict, method="function_calling"
        )
        verdict = llm.invoke(
            [SystemMessage(content=_build_system_prompt()), HumanMessage(content=context)]
        )
    except Exception as e:
        logger.warning(f"质检失败，fail-open 视为达标: {e}")
        return QualityVerdict(passed=True)
    return verdict if verdict is not None else QualityVerdict(passed=True)


def quality_check(state: ResearchState) -> dict:
    """报告级质检：达标 → quality_passed=True；不达标且未到上限 → 补研步骤 + 轮次。"""
    verdict = _judge_safe(state)
    if verdict.passed:
        return {"quality_passed": True}

    rounds = state.get("quality_rounds", 0)
    if rounds >= settings.MAX_QUALITY_ROUNDS:
        logger.warning(f"质检 {rounds} 轮仍不达标，强制放行（issues: {verdict.issues}）")
        return {"quality_passed": True}  # 强放行：原版死循环教训的回归位

    plan = state.get("current_plan")
    gaps = verdict.gap_queries[:3]  # 封顶：防裁判一口气吐十几个查询烧爆成本
    if plan is None or not gaps:
        return {"quality_passed": True}  # 无计划/无补研方向：补不了，放行

    plan = deepcopy(plan)  # 值语义：state 的 plan 是活对象，改副本
    plan.steps.extend(
        ResearchStep(
            title=f"补研：{q}",
            description=q,
            step_type="research",
            need_web_search=True,
            execution_status="pending",
        )
        for q in gaps
    )

    return {"quality_passed": False, "quality_rounds": rounds + 1, "current_plan": plan}
