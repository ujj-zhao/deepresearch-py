"""coordinator 节点单测：假结构化链，零网络零真模型。

覆盖契约：
1. chat → intent + final_report（直答素材就绪，供条件边直连 END）
2. research → 只写 intent，绝不预写 final_report 输出通道
3. fail-open：LLM 异常 / 解析空结果（None）→ research 放行，不抛异常
4. query 以独立 human 消息注入；prompt 渲染 CURRENT_TIME 不留占位符
"""

from datetime import date

from deepresearch.graph.nodes import coordinator as coordinator_mod
from deepresearch.graph.nodes.coordinator import _build_system_prompt, coordinator
from deepresearch.service.schemas import CoordinatorDecision


def _install(monkeypatch, decision=None, boom=False) -> dict:
    """装假模型；holder 记录收到的消息供断言。"""
    holder: dict = {}

    class FakeChain:
        def invoke(self, messages):
            holder["messages"] = list(messages)
            if boom:
                raise RuntimeError("模型服务不可用")
            return decision

    class FakeModel:
        def with_structured_output(self, schema, **kwargs):
            holder["schema"] = schema
            return FakeChain()

    monkeypatch.setattr(coordinator_mod, "get_model", lambda name: FakeModel())
    return holder


def test_chat_writes_intent_and_final_report(monkeypatch):
    holder = _install(monkeypatch, CoordinatorDecision(intent="chat", reply="你好！"))
    update = coordinator({"query": "你好"})

    assert update == {"intent": "chat", "final_report": "你好！"}
    assert holder["schema"] is CoordinatorDecision
    assert holder["messages"][1].content == "你好"  # query 走独立 human 消息


def test_research_writes_intent_only(monkeypatch):
    _install(monkeypatch, CoordinatorDecision(intent="research"))
    update = coordinator({"query": "研究一下 RAG 架构"})

    assert update == {"intent": "research"}
    assert "final_report" not in update  # research 不预写输出通道


def test_llm_failure_fail_open_to_research(monkeypatch):
    """分类器挂了不能成为全图单点：异常 → research 放行（FR-7 同款哲学）。"""
    _install(monkeypatch, boom=True)
    assert coordinator({"query": "你好"}) == {"intent": "research"}


def test_none_decision_fail_open_to_research(monkeypatch):
    """偶发空 tool_calls → with_structured_output 解析为 None，按分类失败放行。"""
    _install(monkeypatch, decision=None)
    assert coordinator({"query": "你好"}) == {"intent": "research"}


def test_prompt_renders_current_time():
    prompt = _build_system_prompt()
    assert "{{ CURRENT_TIME }}" not in prompt
    assert date.today().isoformat() in prompt
