"""researcher 节点测试：monkeypatch get_model 用假 LLM，不依赖网络与真实模型。

覆盖契约：
1. 无事可做（无计划 / 无 pending 步骤）→ 返回空增量
2. 一次并发执行全部 pending 步骤并写回终态（gather 保序，结果按步骤顺序）
3. 程序化预搜索注入 + site_information 记账；免搜/processing 步骤不检索
4. 深拷贝坑：state 里的原 plan 对象绝不能被原地修改
5. LLM 异常 → failed + "ERROR: " 前缀，不抛异常（PRD FR-7）
6. P3-3 KB 路：契约适配注入 / ES 失败降级纯 web / processing 不触 KB
   （hybrid_search 默认被 conftest 的 autouse fixture 换成空结果）
7. P4 步骤级反思：不足补检索重做 / 次数上限强制终态 / 空查询兜底 /
   processing 不反思 / _reflect_safe fail-open 与输入契约
"""

import asyncio
import time

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from deepresearch.core.config import settings
from deepresearch.domain.plan import ResearchPlan, ResearchStep
from deepresearch.graph.nodes import researcher as researcher_mod
from deepresearch.graph.nodes.researcher import _reflect_safe, researcher
from deepresearch.service import knowledge
from deepresearch.service.schemas import StepReflection


class FakeLLM:
    """假 LLM：记录收到的消息，返回固定文本；boom=True 时抛异常。"""

    def __init__(
        self,
        reply: str = "研究结论",
        boom: bool = False,
        delay: float = 0.0,
        boom_titles: tuple = (),
    ):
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


def _step(
    title: str = "步骤",
    *,
    step_type: str = "research",
    need_search: bool = True,
    status: str = "pending",
) -> ResearchStep:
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

    def _install(
        reply: str = "研究结论", boom: bool = False, delay: float = 0.0, boom_titles: tuple = ()
    ) -> FakeLLM:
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
    assert [s.execution_status for s in update["current_plan"].steps] == [
        "completed",
        "failed",
        "completed",
    ]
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
    return {
        "id": f"doc-{seq}",
        "score": 1.0,
        "content": f"KB内容-{seq}",
        "source": "notes.md",
        "seq": seq,
    }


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
        "title": "[KB] notes.md #0",
        "url": "kb://doc-0",
        "content": "KB内容-0",
        "weight": 1.0,  # P4：KB 策展信任权重，恒过过滤闸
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


def test_kb_gate_closed_skips_hybrid(fake_model, monkeypatch):
    """P4 决策闸 False：hybrid_search 零调用（省嵌入），web 路 intact，步骤照常。"""
    fake_model()
    calls: list = []

    async def spy(query, top_k):
        calls.append(query)
        return []

    async def closed():
        return False

    monkeypatch.setattr(knowledge, "hybrid_search", spy)
    monkeypatch.setattr(knowledge, "kb_available", closed)
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert calls == []
    assert len(update["site_information"]) == 3  # web fake 3 条不受影响
    assert update["current_plan"].steps[0].execution_status == "completed"


# ── P4 信息过滤（权重闸）────────────────────────────────────────────


def _fake_web(monkeypatch, results: list[dict]):
    """装假 web_search（覆盖 conftest 的默认 fake），返回给定结果。"""

    @tool
    async def fake(query: str) -> list[dict]:
        """假 web 搜索：返回给定结果。"""
        return results

    monkeypatch.setattr(researcher_mod, "web_search", fake)


def test_low_weight_results_filtered_out(fake_model, monkeypatch):
    """低质结果不注入不记账；滤空不回填，步骤照常 completed（FR-7 不变）。"""
    llm = fake_model()
    _fake_web(
        monkeypatch,
        [
            {"title": "低质", "url": "https://x.com/low", "content": "噪声", "weight": -0.4},
        ],
    )
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert update["site_information"] == []
    assert len(llm.received[0]) == 3  # 无预搜索消息注入
    assert update["current_plan"].steps[0].execution_status == "completed"


def test_threshold_boundary_and_kb_always_pass(fake_model, monkeypatch):
    """== 阈值保留（>= 语义）；KB weight=1.0 在任何阈值下恒过闸。"""
    fake_model()
    monkeypatch.setattr(settings, "SEARCH_WEIGHT_THRESHOLD", 0.6)
    _fake_web(
        monkeypatch,
        [
            {"title": "边界下", "url": "https://x.com/1", "content": "c1", "weight": 0.5},
            {"title": "边界上", "url": "https://x.com/2", "content": "c2", "weight": 0.6},
        ],
    )

    async def fake_hybrid(query, top_k):
        return [_kb_hit(0)]

    monkeypatch.setattr(knowledge, "hybrid_search", fake_hybrid)
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert [s["title"] for s in update["site_information"]] == ["边界上", "[KB] notes.md #0"]


# ── P4 步骤级反思（有界回环）────────────────────────────────────────


def _spy_web(monkeypatch) -> list[str]:
    """装间谍假搜索：记录每次 query，恒返 1 条可信结果。"""
    queries: list[str] = []

    @tool
    async def spy(query: str) -> list[dict]:
        """间谍搜索：记录 query。"""
        queries.append(query)
        return [{"title": "t", "url": "https://x.com/1", "content": "c", "weight": 1.0}]

    monkeypatch.setattr(researcher_mod, "web_search", spy)
    return queries


def _spy_reflect(monkeypatch, verdicts: list[StepReflection]) -> list:
    """装假反思：按序返回给定判定，记录调用。"""
    calls: list = []
    it = iter(verdicts)

    async def fake(step, text):
        calls.append((step.title, text))
        return next(it)

    monkeypatch.setattr(researcher_mod, "_reflect_safe", fake)
    return calls


def test_insufficient_triggers_followup_search(fake_model, monkeypatch):
    """不足 → 用 follow_up_query 补检索重做；两轮来源都记账，补检索消息带缺口前缀。"""
    llm = fake_model()
    queries = _spy_web(monkeypatch)
    _spy_reflect(
        monkeypatch,
        [
            StepReflection(sufficient=False, gaps="缺评估指标", follow_up_query="RAG 评估指标"),
            StepReflection(sufficient=True),
        ],
    )
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert queries == ["A A的描述", "RAG 评估指标"]
    assert len(update["site_information"]) == 2  # 首轮 + 补检索累计记账
    assert len(llm.received) == 2  # 重做一次 LLM
    assert len(llm.received[1]) == 5  # system/任务/引用/检索1/检索2，旧消息保留
    assert "补检索（缺口：缺评估指标）" in llm.received[1][4].content
    assert update["current_plan"].steps[0].execution_status == "completed"


def test_reflection_cap_forces_terminal(fake_model, monkeypatch):
    """一直不足：反思与补检索都被 REFLECTION_MAX_ATTEMPTS 封顶，强制终态（FR-7）。"""
    fake_model()
    queries = _spy_web(monkeypatch)
    never = StepReflection(sufficient=False, gaps="缺", follow_up_query="补")
    calls = _spy_reflect(monkeypatch, [never] * settings.REFLECTION_MAX_ATTEMPTS)
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert len(calls) == settings.REFLECTION_MAX_ATTEMPTS
    assert len(queries) == 1 + settings.REFLECTION_MAX_ATTEMPTS  # 首轮 + N 次补检索
    assert update["current_plan"].steps[0].execution_status == "completed"


def test_empty_followup_query_no_search(fake_model, monkeypatch):
    """判不足但没给查询：无法补检索，强制终态，不拿空 query 打引擎。"""
    fake_model()
    queries = _spy_web(monkeypatch)
    _spy_reflect(monkeypatch, [StepReflection(sufficient=False, gaps="缺", follow_up_query="  ")])
    update = asyncio.run(researcher({"current_plan": _plan(_step("A"))}))

    assert len(queries) == 1  # 只有首轮
    assert update["current_plan"].steps[0].execution_status == "completed"


def test_processing_step_skips_reflection(fake_model, monkeypatch):
    """processing / 免搜步骤无外部信息可补，不反思。"""
    fake_model()
    calls = _spy_reflect(monkeypatch, [])
    asyncio.run(researcher({"current_plan": _plan(_step("汇总", step_type="processing"))}))
    asyncio.run(researcher({"current_plan": _plan(_step("推理", need_search=False))}))
    assert calls == []


# ── _reflect_safe 真函数单测（直名导入捕获原函数，不受 autouse 假反思影响）──


def test_reflect_safe_fail_open_on_error(monkeypatch):
    """裁判 LLM 挂了 → 视为足够，绝不卡死流水线。"""

    def boom(name):
        raise RuntimeError("模型不可用")

    monkeypatch.setattr(researcher_mod, "get_model", boom)
    assert asyncio.run(_reflect_safe(_step("A"), "结论")).sufficient is True


def test_reflect_safe_none_verdict_fail_open(monkeypatch):
    """解析空结果（偶发空 tool_calls）→ 视为足够。"""

    class Chain:
        async def ainvoke(self, messages):
            return None

    class Model:
        def with_structured_output(self, schema, **kwargs):
            return Chain()

    monkeypatch.setattr(researcher_mod, "get_model", lambda name: Model())
    assert asyncio.run(_reflect_safe(_step("A"), "结论")).sufficient is True


def test_reflect_safe_input_contract(monkeypatch):
    """反思输入 = 任务卡 + 研究结论（list 消息，结构化 schema 正确）。"""
    holder: dict = {}

    class Chain:
        async def ainvoke(self, messages):
            holder["messages"] = messages
            return StepReflection(sufficient=True)

    class Model:
        def with_structured_output(self, schema, **kwargs):
            holder["schema"] = schema
            return Chain()

    monkeypatch.setattr(researcher_mod, "get_model", lambda name: Model())
    asyncio.run(_reflect_safe(_step("A"), "研究结论全文"))

    assert holder["schema"] is StepReflection
    assert isinstance(holder["messages"], list)
    assert "A" in holder["messages"][1].content  # 任务卡
    assert "研究结论全文" in holder["messages"][1].content
