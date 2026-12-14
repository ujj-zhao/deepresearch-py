"""quality_check 节点单测：假 verdict，零网络零真模型。

覆盖：
1. 达标 → 只写 quality_passed=True
2. 不达标且未到上限 → 补研步骤（pending）+ 轮次；state 原 plan 不动（deepcopy）
3. 上限强放行 / 无计划放行 / 空 gaps 放行 / gaps 封顶 3 条
4. _judge_safe：异常/None fail-open；输入含研究问题与报告全文
"""

from deepresearch.core.config import settings
from deepresearch.domain.plan import ResearchPlan, ResearchStep
from deepresearch.graph.nodes import quality_check as qc_mod
from deepresearch.graph.nodes.quality_check import _judge_safe, quality_check
from deepresearch.service.schemas import QualityVerdict


def _plan() -> ResearchPlan:
    return ResearchPlan(
        title="t",
        thought="t",
        has_enough_context=False,
        steps=[ResearchStep(title="A", description="d", execution_status="completed")],
    )


def _verdict(monkeypatch, v: QualityVerdict):
    monkeypatch.setattr(qc_mod, "_judge_safe", lambda state: v)


def test_passed_writes_flag_only(monkeypatch):
    _verdict(monkeypatch, QualityVerdict(passed=True))
    assert quality_check({"final_report": "r", "current_plan": _plan()}) == {"quality_passed": True}


def test_fail_appends_pending_steps_and_rounds(monkeypatch):
    plan = _plan()
    _verdict(monkeypatch, QualityVerdict(passed=False, issues="缺X", gap_queries=["q1", "q2"]))
    update = quality_check({"final_report": "r", "current_plan": plan, "query": "q"})

    assert update["quality_passed"] is False
    assert update["quality_rounds"] == 1
    new = update["current_plan"]
    assert new is not plan
    assert [s.execution_status for s in plan.steps] == ["completed"]  # 原 plan 不动
    assert [s.title for s in new.steps] == ["A", "补研：q1", "补研：q2"]
    assert all(s.execution_status == "pending" and s.need_web_search for s in new.steps[1:])


def test_cap_forces_pass(monkeypatch):
    """轮次到顶强制放行：原版死循环教训的回归位。"""
    _verdict(monkeypatch, QualityVerdict(passed=False, gap_queries=["q"]))
    state = {"current_plan": _plan(), "quality_rounds": settings.MAX_QUALITY_ROUNDS}
    assert quality_check(state) == {"quality_passed": True}


def test_no_plan_or_empty_gaps_pass(monkeypatch):
    """无计划/无补研方向：补不了就放行，不空转回环。"""
    _verdict(monkeypatch, QualityVerdict(passed=False, gap_queries=["q"]))
    assert quality_check({}) == {"quality_passed": True}

    _verdict(monkeypatch, QualityVerdict(passed=False, gap_queries=[]))
    assert quality_check({"current_plan": _plan()}) == {"quality_passed": True}


def test_gaps_capped_at_three(monkeypatch):
    _verdict(monkeypatch, QualityVerdict(passed=False, gap_queries=[f"q{i}" for i in range(5)]))
    update = quality_check({"current_plan": _plan()})
    assert len(update["current_plan"].steps) == 1 + 3


# ── _judge_safe 真函数单测（直名导入，不受 conftest 假质检影响）──────


def test_judge_fail_open_on_error(monkeypatch):
    def boom(name):
        raise RuntimeError("模型不可用")

    monkeypatch.setattr(qc_mod, "get_model", boom)
    assert _judge_safe({"final_report": "r"}).passed is True


def test_judge_none_fail_open(monkeypatch):
    class Chain:
        def invoke(self, messages):
            return None

    class Model:
        def with_structured_output(self, schema, **kwargs):
            return Chain()

    monkeypatch.setattr(qc_mod, "get_model", lambda name: Model())
    assert _judge_safe({"final_report": "r"}).passed is True


def test_judge_input_contract(monkeypatch):
    holder: dict = {}

    class Chain:
        def invoke(self, messages):
            holder["messages"] = messages
            return QualityVerdict(passed=True)

    class Model:
        def with_structured_output(self, schema, **kwargs):
            holder["schema"] = schema
            return Chain()

    monkeypatch.setattr(qc_mod, "get_model", lambda name: Model())
    _judge_safe({"query": "LangGraph", "final_report": "报告全文", "current_plan": _plan()})

    assert holder["schema"] is QualityVerdict
    content = holder["messages"][1].content
    assert "LangGraph" in content  # 研究问题（判覆盖度的依据）
    assert "报告全文" in content
