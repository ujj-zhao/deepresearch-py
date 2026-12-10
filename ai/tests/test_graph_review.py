"""M2 图级测试：计划审批环（interrupt / resume / checkpointer）。

这些机制只在「编译后的图 + checkpointer + 真实 invoke 循环」同时存在时才存在，
单测节点函数或路由函数都覆盖不到（models.json 路径 bug 的教训：接缝之外无测试）。

五个场景各防一个 bug：
- 暂停发生（S1）：edges 没接岔 / checkpointer 没挂 → 根本停不下来；
- 通过跑完（S2）：after_human_feedback 路由错、resume 值没传进节点；
- 驳回重规划（S3）：意见没注入 planner → 驳回形同虚设；
- 上限强放行（S4）：强放行忘清 feedback_content → planner⇄human_feedback 死循环；
- 跨实例续跑（S5）：误用 MemorySaver / thread_id 没生效 → --resume 是假的。

真 LLM 与审批交互质量不在本文件职责内（那是真模型验收的事）。
"""

import asyncio

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

# tests/ 无 __init__.py：pytest 会把测试目录插进 sys.path，按顶层模块名导入
# isort: skip_file 不适用，单独 noqa 本地模块导入
from test_graph_smoke import FakeReporter, FakeResearcher, _make_plan  # noqa: I001  见上行注释

from deepresearch.core.checkpoint import get_async_checkpointer
from deepresearch.domain.plan import ResearchPlan
from deepresearch.graph.build import build_graph
from deepresearch.graph.nodes import planner as planner_mod
from deepresearch.graph.nodes import reporter as reporter_mod
from deepresearch.graph.nodes import researcher as researcher_mod


class RecordingPlanner:
    """FakePlanner 加强版：记录每次调用收到的消息，供断言"意见已注入上下文"。"""

    def __init__(self, plan: ResearchPlan) -> None:
        self._plan = plan
        self.received: list = []

    def with_structured_output(self, schema, **kwargs):
        return self

    def invoke(self, messages):
        self.received.append(messages)
        return self._plan.model_copy(deep=True)


def _input(**extra) -> dict:
    """审批模式的标准输入（auto_accept_plan=False，可覆盖任意键）。"""
    return {"query": "q", "max_step_num": 3, "auto_accept_plan": False, "messages": [], **extra}


def _show(title: str, value) -> None:
    """观察用打印：pytest 默认捕获输出，需用 -s 运行才可见。"""
    print(f"\n----- {title} -----")
    print(value)


def _state(out: dict) -> dict:
    """只挑关键字段，避免整份 state（含长报告和消息列表）刷屏。"""
    keys = ("plan_iterations", "feedback_content", "__interrupt__", "final_report")
    return {k: out[k] for k in keys if k in out}


def _graph(monkeypatch, plan, researcher=None, saver=None):
    """把假模型装进三个节点模块的命名空间，返回 (graph, config, fake_planner, researcher)。

    P3 起 researcher 为 async 节点，图只能 ainvoke；缺省 MemorySaver 支持 async，
    sqlite 场景由调用方传 get_async_checkpointer 产出的 AsyncSqliteSaver。
    """
    researcher = researcher or FakeResearcher()
    fake_planner = RecordingPlanner(plan)
    monkeypatch.setattr(planner_mod, "get_model", lambda name: fake_planner)
    monkeypatch.setattr(researcher_mod, "get_model", lambda name: researcher)
    monkeypatch.setattr(reporter_mod, "get_model", lambda name: FakeReporter())
    graph = build_graph(saver or MemorySaver())
    config = {"configurable": {"thread_id": "t-1"}, "recursion_limit": 50}
    return graph, config, fake_planner, researcher


def _invoke(graph, payload, config):
    """同步测试桥接异步图：researcher 是 async 节点，同步 invoke 会直接抛错。"""
    return asyncio.run(graph.ainvoke(payload, config))


def test_review_pauses_with_plan(monkeypatch):
    """S1：--review 语义下 invoke 停在审批点，payload 带完整计划（CLI 渲染的数据源）。"""
    graph, config, _, _ = _graph(monkeypatch, _make_plan())
    out = _invoke(graph, _input(), config)
    assert "__interrupt__" in out
    payload = out["__interrupt__"][0].value
    _show("第一次 invoke 返回", _state(out))
    _show("审批 payload（CLI 渲染的数据源）", payload)
    assert payload["title"] == "LangGraph 调研"
    assert [s["title"] for s in payload["steps"]] == ["技术背景", "汇总结论"]
    assert payload["steps"][0]["need_web_search"] is True


def test_accept_resumes_and_completes(monkeypatch):
    """S2：resume 通过 → 图跑完出报告；审批计数 +1，2 个研究步骤照常并发执行。"""
    graph, config, _, researcher = _graph(monkeypatch, _make_plan())
    first = _invoke(graph, _input(), config)
    _show("第一次 invoke 返回", _state(first))
    out = _invoke(graph, Command(resume={"accept": True, "feedback": ""}), config)
    _show("通过后 invoke 返回（应无 __interrupt__）", _state(out))
    _show("researcher 调用次数", researcher.calls)
    assert "__interrupt__" not in out
    assert out["final_report"] == "LLM成稿"  # reporter 接缝是 FakeReporter
    assert researcher.calls == 2
    assert out["plan_iterations"] == 1


def test_rejection_replans_with_feedback(monkeypatch):
    """S3：resume 驳回 → planner 重跑且意见进了消息；未超限则再次停在审批点。"""
    graph, config, fake_planner, _ = _graph(monkeypatch, _make_plan())
    first = _invoke(graph, _input(), config)
    _show("第一次 invoke 返回", _state(first))
    out = _invoke(
        graph, Command(resume={"accept": False, "feedback": "把步骤2删掉"}), config
    )
    _show("驳回后 invoke 返回（应再次停在审批点）", _state(out))
    _show("planner 调用次数", len(fake_planner.received))
    for i, msgs in enumerate(fake_planner.received, 1):
        print(f"\n----- planner 第 {i} 次收到的消息 -----")
        for m in msgs:
            print(f"  {type(m).__name__}: {str(m.content)[:100]}")
    assert len(fake_planner.received) == 2  # planner 被驳回弹回来了
    assert any("把步骤2删掉" in str(m) for m in fake_planner.received[1])
    assert "__interrupt__" in out  # iterations=1 < max=3：再次暂停（原版 withoutResume 语义）


def test_iteration_cap_forces_pass_without_second_pause(monkeypatch):
    """S4：max_plan_iterations=1 时驳回不再触发第二次暂停，强放行直达终点。

    回归位：强放行分支必须清空 feedback_content——不清的话 after_human_feedback
    会看着上轮残留意见再弹回 planner，死循环直到炸 recursion_limit。
    """
    graph, config, fake_planner, researcher = _graph(monkeypatch, _make_plan())
    first = _invoke(graph, _input(max_plan_iterations=1), config)
    _show("第一次 invoke 返回", _state(first))
    out = _invoke(
        graph, Command(resume={"accept": False, "feedback": "还是不行"}), config
    )
    _show("驳回后 invoke 返回（超限应强放行、不再暂停）", _state(out))
    _show(
        "planner / researcher 调用次数",
        (len(fake_planner.received), researcher.calls),
    )
    assert "__interrupt__" not in out  # 没有第二次暂停
    assert "final_report" in out
    assert len(fake_planner.received) == 2
    assert researcher.calls == 2


def test_sqlite_checkpoint_resumes_in_new_graph(monkeypatch, tmp_path):
    """S5：暂停状态落盘 sqlite，"新进程"（新 saver + 新编译图）按 thread_id 读回并续跑。

    async 执行必须配 AsyncSqliteSaver（同步 SqliteSaver 不支持 async 方法）；
    两段 async with 各开一条连接，模拟"进程退出 → 新进程重开"。
    """
    db = str(tmp_path / "cp.sqlite")

    async def scenario():
        async with get_async_checkpointer(db) as saver:
            graph, config, _, _ = _graph(monkeypatch, _make_plan(), saver=saver)
            out = await graph.ainvoke(_input(), config)
            assert "__interrupt__" in out
            _show("第一次 invoke 返回", _state(out))

        async with get_async_checkpointer(db) as saver2:
            graph2, config2, _, researcher2 = _graph(monkeypatch, _make_plan(), saver=saver2)
            snapshot = await graph2.aget_state(config2)
            _show("新图 snapshot.next（应停在 human_feedback）", snapshot.next)
            _show("新图读回的 interrupt（来自 sqlite）", snapshot.tasks[0].interrupts[0].value)
            assert snapshot.next == ("human_feedback",)
            assert snapshot.tasks[0].interrupts[0].value["title"] == "LangGraph 调研"

            done = await graph2.ainvoke(Command(resume={"accept": True, "feedback": ""}), config2)
            _show("新图 resume 后 final_report", done["final_report"])
            _show("新图 researcher 调用次数", researcher2.calls)
            assert done["final_report"] == "LLM成稿"  # 新图同样走 fake reporter
            assert researcher2.calls == 2

    asyncio.run(scenario())
