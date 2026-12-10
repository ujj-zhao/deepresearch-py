"""reporter 节点（M2 prompt 版）：研究素材交 LLM 汇总成稿（PRD FR-8）。

对照 Java 版 ReporterNode（理解报告 §3.3.1），消息顺序：
1. system = reporter.md 全文。**该模板零占位符**（实测 grep 无 {{ }}），
   原文即终稿——别学 planner/researcher 写 replace，写了就是空转；
2. 需求卡：原版 RESEARCH_FORMAT 常量逐字照抄（Task=plan.title / Description=plan.thought）；
3. 每条 research_results 一个 HumanMessage。原版按 researcher_content_i 收集"连续前缀"，
   我们的累加通道天然有序——黑板设计的红利。
failed 步骤素材（带 ERROR: 前缀）照常传入，由 prompt 的 credibility 约束处置，代码不筛选。

降级（FR-7，错误不炸图）：LLM 失败 → 回退 M1 纯拼接版；
results 为空同样直接走拼接——没素材别喂 LLM，只会诱发幻觉。

契约不变：读 research_results / current_plan / site_information，
返回 {"final_report": markdown}（覆盖通道）。
"""

from functools import lru_cache
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from deepresearch.core.llm import get_model
from deepresearch.domain.state import ResearchState

# prompts/ 在 ai/ 根下：nodes -> graph -> deepresearch -> src -> ai（与 planner 一致）
PROMPTS_DIR = Path(__file__).resolve().parents[4] / "prompts"

# 原版 RESEARCH_FORMAT（ReporterNode L73）：需求卡模板
_REQUIREMENTS_CARD = "# Research Requirements\n\n## Task\n\n{title}\n\n## Description\n\n{thought}"


@lru_cache
def _load_system_prompt() -> str:
    """加载 reporter.md。无占位符可安全缓存全文（researcher 教训：别缓存带时间的渲染结果）。"""
    return (PROMPTS_DIR / "reporter.md").read_text(encoding="utf-8")


def _extract_text(response) -> str:
    """把 LLM 回复压成纯文本。DeepSeek 恒返回 str；内容块列表是防御性兜底。"""
    content = response.content
    if isinstance(content, str):
        return content
    parts = [b.get("text", "") if isinstance(b, dict) else str(b) for b in content]
    return "\n".join(p for p in parts if p)


def _assemble_fallback(state: ResearchState) -> str:
    """M1 最小版：纯代码拼接，LLM 失败或无素材时的兜底报告。"""
    plan = state.get("current_plan")
    title = plan.title if plan is not None else "研究报告"
    results = state.get("research_results", [])

    if not results:
        return f"# {title}\n\n（无研究结果：计划为空或全部失败）"

    sections = [f"# {title}\n"]
    for i, r in enumerate(results, 1):
        mark = "completed" if r["status"] == "completed" else "FAILED"
        sections.append(f"## 步骤 {i}：{r['title']}（{mark}）\n\n{r['content']}\n")

    sources = state.get("site_information", [])
    if sources:
        refs = "\n".join(f"- [{s['title']}]({s['url']})" for s in sources)
        sections.append(f"## 参考来源\n\n{refs}\n")

    return "\n".join(sections)


def reporter(state: ResearchState) -> dict:
    """报告节点：素材齐备走 LLM 成稿，失败/无素材回退拼接版。"""
    results = state.get("research_results", [])
    if not results:
        return {"final_report": _assemble_fallback(state)}

    messages: list = [SystemMessage(content=_load_system_prompt())]
    plan = state.get("current_plan")
    if plan is not None:
        messages.append(
            HumanMessage(content=_REQUIREMENTS_CARD.format(title=plan.title, thought=plan.thought))
        )
    for r in results:
        messages.append(HumanMessage(content=r["content"]))

    try:
        text = _extract_text(get_model("reporter").invoke(messages))
    except Exception:  # 成稿失败不炸图（FR-7）：降级到拼接版，素材本身是可靠的
        return {"final_report": _assemble_fallback(state)}
    return {"final_report": text}
