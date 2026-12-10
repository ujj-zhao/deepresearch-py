"""researcher 节点测试：monkeypatch get_model 用假 LLM，不依赖网络与真实模型。

覆盖契约：
1. 无事可做（无计划 / 无 pending 步骤）→ 返回空增量
2. 一次并发执行全部 pending 步骤并写回终态（gather 保序，结果按步骤顺序）
3. 程序化预搜索注入 + site_information 记账；免搜/processing 步骤不检索
4. 深拷贝坑：state 里的原 plan 对象绝不能被原地修改
5. LLM 异常 → failed + "ERROR: " 前缀，不抛异常（PRD FR-7）
6. P3-3 KB 路：契约适配注入 / ES 失败降级纯 web / processing 不触 KB
   （hybrid_search 默认被 conftest 的 autouse fixture 换成空结果）
"""

import asyncio
import time

import pytest
from langchain_core.messages import AIMessage

from deepresearch.core.config import settings
from deepresearch.domain.plan import ResearchPlan, ResearchStep
from deepresearch.graph.nodes import researcher as researcher_mod
from deepresearch.graph.nodes.researcher import researcher
from deepresearch.service import knowledge


class FakeLLM:
    """假 LLM：记录收到的消息，返回固定文本；boom=True 时抛异常。"""

    def __init__(self, reply: str = "研究结论", boom: bool = False, delay: float = 0.0,
                 boom_titles: tuple = ()):
        self.reply = reply
        self.boom = boom
        self.delay = delay
        self.boom_titles = boom_titles
        self.received: list = []

    async def ainvoke(self, messages):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.received.append(list(messages))
        task = messages[1].content
        if self.boom or any(t in task for t in self.boom_titles):
            raise RuntimeError("模型服务不可用")
        return AIMessage(content=self.reply)


def _plan(*steps: ResearchStep) -> ResearchPlan:
    return ResearchPlan(title="测试计划", thought="略", has_enough_context=False, steps=list(steps))


def _step(title: str = "步骤", *, step_type: str = "research", need_search: bool = True,
          status: str = "pending") -> ResearchStep:
    return ResearchStep(
        title=title,
        description=f"{title}的描述",
        step_type=step_type,
        need_web_search=need_search,
        execution_status=status,
    )


@pytest.fixture
def fake_model(monkeypatch):
    """把 researcher 模块的 get_model 换成返回 FakeLLM，并暴露实例供断言。"""
    holder: dict[str, FakeLLM] = {}

    def _install(reply: str = "研究结论", boom: bool = False, delay: float = 0.0,
                 boom_titles: tuple = ()) -> FakeLLM:
        fake = FakeLLM(reply=reply, boom=boom, delay=delay, boom_titles=boom_titles)
        holder["llm"] = fake
        monkeypatch.setattr(researcher_mod, "get_model", lambda name: fake)
        return fake

    return _install


def test_no_plan_returns_empty():
    assert asyncio.run(researcher({"query": "q"})) == {}


def test_all_steps_terminal_returns_empty(fake_model):
    llm = fake_model()
    state = {"current_plan": _plan(_step(status="completed"), _step("p2", status="failed"))}
    assert asyncio.run(researcher(state)) == {}
    assert llm.received == []  # 一步都不该执行


def test_executes_all_pending(fake_model):
    fake_model()
    s1, s2, s3 = _step("A"), _step("B"), _step("C", need_search=False)
    state = {"current_plan": _plan(s1, s2, s3)}
    update = asyncio.run(researcher(state))

    new_plan = update["current_plan"]
    assert [s.execution_status for s in new_plan.steps] == ["completed", "completed", "completed"]
    assert new_plan.steps[0].execution_result == "研究结论"
    assert len(update["research_results"]) == 3
    assert [r["title"] for r in update["research_results"]] == ["A", "B", "C"]

def test_parallel_speedup(fake_model):
    fake_model(delay=0.1)
    state = {"current_plan": _plan(_step("A"), _step("B"), _step("C"))}
    t0 = time.perf_counter()
    update = asyncio.run(researcher(state))
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.25  # 并行 ≈0.1s；串行 ≥0.3s，阈值留足余量防抖
    assert [r["title"] for r in update["research_results"]] == ["A", "B", "C"]

def test_single_step_failure_isolated(fake_model):
    fake_model(boom_titles=("B",))
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"), _step("B"), _step("C"))}))
    assert [s.execution_status for s in update["current_plan"].steps] == \
        ["completed", "failed", "completed"]
    assert update["research_results"][1]["content"].startswith("ERROR: ")
    assert len(update["site_information"]) == 9  # 失败步的检索来源仍记账（3步×3条）

def test_deepcopy_contract_state_plan_untouched(fake_model):
    """最隐蔽的坑：返回的是新对象，state 里的原 plan 必须保持 pending 原样。"""
    fake_model()
    original = _plan(_step("A"))
    state = {"current_plan": original}
    update = asyncio.run(researcher(state))

    assert update["current_plan"] is not original
    assert original.steps[0].execution_status == "pending"
    assert original.steps[0].execution_result is None


def test_research_step_injects_presearch(fake_model):
    llm = fake_model()
    state = {"current_plan": _plan(_step("LangGraph"))}
    update = asyncio.run(researcher(state))

    # 记账：mock 检索 3 条来源进 site_information（累加通道）
    assert len(update["site_information"]) == 3
    assert {"title", "url", "content"} <= set(update["site_information"][0])
    # 消息结构：system 模板 + 任务卡 + 引用约束 + 预搜索结果
    # received 每次调用记一份消息列表，单步计划取第一份
    msgs = llm.received[0]
    assert isinstance(msgs[0].content, str)
    assert "{{ locale }}" not in msgs[0].content  # 占位符已替换
    assert "LangGraph" in msgs[1].content  # 任务卡
    assert "References section" in msgs[2].content  # 引用硬约束
    assert "以下是搜索结果" in msgs[3].content
    assert any("LangGraph" in m.content for m in msgs[3:])  # query 用了 title+description


def test_no_search_for_processing_or_flag_off(fake_model):
    llm = fake_model()
    update = asyncio.run(researcher({"current_plan": _plan(_step("汇总", step_type="processing"))}))
    assert update["site_information"] == []
    assert len(llm.received[0]) == 3  # 一次调用，3 条消息（无预搜索消息）
    assert update["research_results"][0]["status"] == "completed"

    llm2 = fake_model()
    update2 = asyncio.run(researcher({"current_plan": _plan(_step("推理", need_search=False))}))
    assert update2["site_information"] == []
    assert len(llm2.received[0]) == 3


def test_llm_failure_marks_step_failed_not_raise(fake_model):
    fake_model(boom=True)
    state = {"current_plan": _plan(_step("A"))}
    update = asyncio.run(researcher(state))  # 不应抛异常

    step = update["current_plan"].steps[0]
    assert step.execution_status == "failed"
    assert step.execution_result.startswith("ERROR: ")
    assert update["research_results"][0]["status"] == "failed"
    # 检索已发生的来源仍记账（事实通道不因后续失败而丢弃）
    assert len(update["site_information"]) == 3


def test_non_string_content_coerced(fake_model):
    """部分 provider 返回内容块列表：统一压成纯文本写回，不留 repr 垃圾。"""
    fake_model(reply=[{"type": "text", "text": "块1"}, {"type": "text", "text": "块2"}])
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))
    assert update["research_results"][0]["content"] == "块1\n块2"
    assert update["current_plan"].steps[0].execution_status == "completed"


# ── P3-3 KB 路契约 ──────────────────────────────────────────────────


def _kb_hit(seq: int) -> dict:
    """hybrid_search 的真实返回契约（与 core/es.py _hits 一致）。"""
    return {"id": f"doc-{seq}", "score": 1.0, "content": f"KB内容-{seq}",
            "source": "notes.md", "seq": seq}


def test_kb_results_adapted_and_injected(fake_model, monkeypatch):
    """KB 命中适配成 web 契约：web 在前 KB 在后，url=kb://，消息含 KB 内容。"""
    llm = fake_model()
    received: dict = {}

    async def fake_hybrid(query, top_k):
        received["query"], received["top_k"] = query, top_k
        return [_kb_hit(0), _kb_hit(1)]

    monkeypatch.setattr(knowledge, "hybrid_search", fake_hybrid)
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert received["top_k"] == settings.KB_TOP_K  # 配置透传
    assert "A" in received["query"]  # query 用了 title+description
    sites = update["site_information"]
    assert len(sites) == 5  # web mock 3 条 + KB 2 条
    assert sites[3] == {
        "title": "[KB] notes.md #0", "url": "kb://doc-0", "content": "KB内容-0",
    }
    assert sites[4]["url"] == "kb://doc-1"
    # 预搜索消息（第 4 条）里 KB 内容与 web 内容共存
    assert "KB内容-0" in llm.received[0][3].content
    assert update["current_plan"].steps[0].execution_status == "completed"


def test_kb_failure_degrades_to_web(fake_model, monkeypatch):
    """ES 挂了：KB 路降级为空，web 3 条 intact，步骤照常 completed（FR-7 延伸）。"""
    fake_model()

    async def boom(query, top_k):
        raise ConnectionError("ES 不可用")

    monkeypatch.setattr(knowledge, "hybrid_search", boom)
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert update["current_plan"].steps[0].execution_status == "completed"
    assert len(update["site_information"]) == 3
    assert all(not s["url"].startswith("kb://") for s in update["site_information"])


def test_processing_step_skips_kb(fake_model, monkeypatch):
    """processing / 免搜步骤不触 KB：hybrid_search 零调用。"""
    fake_model()
    calls: list = []

    async def spy(query, top_k):
        calls.append(query)
        return []

    monkeypatch.setattr(knowledge, "hybrid_search", spy)
    asyncio.run(researcher({"current_plan": _plan(_step("汇总", step_type="processing"))}))
    asyncio.run(researcher({"current_plan": _plan(_step("推理", need_search=False))}))
    assert calls == []
