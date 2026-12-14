"""图级冒烟测试：假模型 + mock 检索跑通全图，验证的是"管道"而非模型输出质量。

覆盖三件事：
1. 拓扑：planner→researcher（一次并发做完全部步骤）→reporter→END；
2. reducer 合并：累加通道（research_results/site_information/messages）与
   覆盖通道（current_plan/final_report）在真实图执行下的行为；
3. 失败降级贯穿全图（FR-7）：LLM 抛错 → 步骤 failed → 图继续 → 报告标注 FAILED。

真 LLM 的输出质量不在本测试职责内（那是真模型验收的事）。
"""

import asyncio

from langchain_core.messages import AIMessage

from deepresearch.core.config import settings
from deepresearch.domain.plan import ResearchPlan, ResearchStep
from deepresearch.graph.build import build_graph
from deepresearch.graph.nodes import coordinator as coordinator_mod
from deepresearch.graph.nodes import planner as planner_mod
from deepresearch.graph.nodes import quality_check as qc_mod
from deepresearch.graph.nodes import reporter as reporter_mod
from deepresearch.graph.nodes import researcher as researcher_mod
from deepresearch.service.schemas import CoordinatorDecision, QualityVerdict


class FakePlanner:
    """顶替 with_structured_output(ResearchPlan) 链：invoke 直接返回给定计划。"""

    def __init__(self, plan: ResearchPlan) -> None:
        self._plan = plan

    def with_structured_output(self, schema, **kwargs):
        return self

    def invoke(self, messages):
        return self._plan.model_copy(deep=True)


class FakeResearcher:
    """计数 spy：每步返回不同文本；P3 并行后 calls = 执行的步骤数（节点只调一次）。"""

    def __init__(self) -> None:
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        return AIMessage(content=f"研究结果{self.calls}")


class BoomResearcher:
    """模拟 LLM 调用抛错的 researcher。"""

    async def ainvoke(self, messages):
        raise RuntimeError("LLM 挂了")


class FakeReporter:
    """reporter 接缝的假模型：M2 起 reporter 节点真调 get_model，不 patch 会打真 API。"""

    def invoke(self, messages):
        return AIMessage(content="LLM成稿")


class BoomReporter(FakeReporter):
    """模拟成稿 LLM 抛错：验证回退拼接版（FR-7）。"""

    def invoke(self, messages):
        raise RuntimeError("成稿 LLM 挂了")


class CountingReporter(FakeReporter):
    """计数 reporter：质检回环用例断言成稿次数。"""

    def __init__(self):
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return super().invoke(messages)


def _make_plan(enough: bool = False) -> ResearchPlan:
    return ResearchPlan(
        title="LangGraph 调研",
        thought="t",
        has_enough_context=enough,
        steps=[
            ResearchStep(title="技术背景", description="d1", need_web_search=True),
            ResearchStep(
                title="汇总结论",
                description="d2",
                step_type="processing",
                need_web_search=False,
            ),
        ],
    )


def _run(monkeypatch, plan: ResearchPlan, researcher=None, reporter=None):
    """把假模型装进三个节点模块的命名空间（节点在调用时才查模块全局名）。"""
    researcher = researcher or FakeResearcher()
    reporter = reporter or FakeReporter()
    monkeypatch.setattr(planner_mod, "get_model", lambda name: FakePlanner(plan))
    monkeypatch.setattr(researcher_mod, "get_model", lambda name: researcher)
    monkeypatch.setattr(reporter_mod, "get_model", lambda name: reporter)
    out = asyncio.run(build_graph().ainvoke({"query": "LangGraph 怎么样", "max_step_num": 3}))
    return out, researcher


def test_full_loop_completes_all_steps(monkeypatch):
    out, researcher = _run(monkeypatch, _make_plan())
    # 并行版：节点一次跑完，LLM 每步调一次 → calls = 步骤数
    assert researcher.calls == 2
    assert [s.execution_status for s in out["current_plan"].steps] == ["completed", "completed"]
    # 累加通道：两步各贡献一条结果；只有步骤 1 检索，mock 恒返 3 条来源
    assert len(out["research_results"]) == 2
    assert len(out["site_information"]) == 3
    assert len(out["messages"]) == 2  # planner/reporter 不写 messages
    # 覆盖通道：M2 起 final_report 来自 LLM（fake 返回固定文本；拼接版另有专测）
    assert out["final_report"] == "LLM成稿"


def test_reporter_falls_back_to_assembly(monkeypatch):
    """FR-7 报告侧：成稿 LLM 抛错 → 回退 M1 拼接版，素材与来源不丢。"""
    out, _ = _run(monkeypatch, _make_plan(), reporter=BoomReporter())
    assert "技术背景" in out["final_report"]
    assert "汇总结论" in out["final_report"]
    assert "参考来源" in out["final_report"]


def test_enough_context_skips_research(monkeypatch):
    """planner 出口捷径：has_enough_context=True 直接去 reporter，一圈都不转。"""
    out, researcher = _run(monkeypatch, _make_plan(enough=True))
    assert researcher.calls == 0
    assert "无研究结果" in out["final_report"]


def test_step_failure_does_not_break_graph(monkeypatch):
    """FR-7 端到端：LLM 抛错不中断图，两步都 failed，报告仍产出并标注。

    reporter 也用 Boom：failed 素材走 LLM 路径时断言不到拼接特征（FAILED/ERROR）。
    """
    out, _ = _run(monkeypatch, _make_plan(), researcher=BoomResearcher(), reporter=BoomReporter())
    assert [s.execution_status for s in out["current_plan"].steps] == ["failed", "failed"]
    assert out["final_report"].startswith("# LangGraph 调研")
    assert "FAILED" in out["final_report"]
    assert "ERROR:" in out["final_report"]


def test_chat_short_circuits_pipeline(monkeypatch):
    """P4 分诊：chat 直答写 final_report 直达 END，流水线节点零调用、零检索记账。

    覆盖 conftest 的默认 research 假 coordinator（后设置的 monkeypatch 生效）。
    """

    class ChatChain:
        def invoke(self, messages):
            return CoordinatorDecision(intent="chat", reply="你好！我是深度研究助手。")

    class ChatModel:
        def with_structured_output(self, schema, **kwargs):
            return ChatChain()

    monkeypatch.setattr(coordinator_mod, "get_model", lambda name: ChatModel())
    out, researcher = _run(monkeypatch, _make_plan())

    assert out["final_report"] == "你好！我是深度研究助手。"
    assert researcher.calls == 0  # planner 的假模型也没被调（计划未生成）
    assert "current_plan" not in out
    assert out.get("research_results", []) == []
    assert out.get("site_information", []) == []


# ── P4 报告级质检回环 ───────────────────────────────────────────────


def test_quality_loop_researches_and_rereports(monkeypatch):
    """全回环：首轮不达标 → 补研步骤被执行 → 重成稿 → 二轮达标 → END。"""
    verdicts = iter(
        [
            QualityVerdict(passed=False, issues="缺X", gap_queries=["补充方向"]),
            QualityVerdict(passed=True),
        ]
    )
    monkeypatch.setattr(qc_mod, "_judge_safe", lambda state: next(verdicts))

    reporter = CountingReporter()
    out, researcher = _run(monkeypatch, _make_plan(), reporter=reporter)

    assert reporter.calls == 2  # 重成稿一次
    assert researcher.calls == 3  # 初始 2 步 + 补研 1 步
    assert any(r["title"] == "补研：补充方向" for r in out["research_results"])
    assert out["final_report"] == "LLM成稿"
    assert out["quality_passed"] is True


def test_quality_loop_bounded_by_max_rounds(monkeypatch):
    """死循环回归位：裁判恒不达标 → 必在 1+MAX_QUALITY_ROUNDS 次成稿后强制放行终止。"""
    monkeypatch.setattr(
        qc_mod,
        "_judge_safe",
        lambda state: QualityVerdict(passed=False, gap_queries=["补"]),
    )
    reporter = CountingReporter()
    out, _ = _run(monkeypatch, _make_plan(), reporter=reporter)

    assert reporter.calls == 1 + settings.MAX_QUALITY_ROUNDS
    assert out["quality_passed"] is True  # 强放行
    assert out["final_report"] == "LLM成稿"
