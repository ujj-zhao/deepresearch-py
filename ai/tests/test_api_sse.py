
import json

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from deepresearch.core.config import settings
from deepresearch.domain.plan import ResearchPlan, ResearchStep
from deepresearch.graph.nodes import planner as planner_mod
from deepresearch.graph.nodes import reporter as reporter_mod
from deepresearch.graph.nodes import researcher as researcher_mod
from deepresearch.main import app


class FakePlanner:
    """模拟 with_structured_output 链：记录调用次数，返回计划副本。"""

    def __init__(self, plan: ResearchPlan):
        self._plan = plan
        self.calls = 0

    def with_structured_output(self, schema, **kwargs):
        return self

    def invoke(self, messages):
        self.calls += 1
        return self._plan.model_copy(deep=True)


class FakeResearcher:
    async def ainvoke(self, messages):
        return AIMessage(content="研究结果")


class FakeReporter:
    def invoke(self, messages):
        return AIMessage(content="LLM成稿")


def _plan() -> ResearchPlan:
    return ResearchPlan(
        title="LangGraph 调研",
        thought="先摸清机制再落方案",
        has_enough_context=False,
        steps=[
            ResearchStep(title="技术背景", description="d1", need_web_search=False),
            ResearchStep(
                title="汇总结论", description="d2", step_type="processing", need_web_search=False
            ),
        ],
    )


def _patch_models(monkeypatch, planner: FakePlanner | None = None):
    planner = planner or FakePlanner(_plan())
    monkeypatch.setattr(planner_mod, "get_model", lambda name: planner)
    monkeypatch.setattr(researcher_mod, "get_model", lambda name: FakeResearcher())
    monkeypatch.setattr(reporter_mod, "get_model", lambda name: FakeReporter())
    return planner


@pytest.fixture
def client(tmp_path, monkeypatch):
    """每个用例独立 sqlite 检查点文件，避免用例间线程数据串味。"""
    monkeypatch.setattr(settings, "CHECKPOINT_DB", str(tmp_path / "cp.sqlite"))
    _patch_models(monkeypatch)
    with TestClient(app) as c:
        yield c


def parse(text: str) -> list[tuple[str, dict]]:
    """SSE 文本 → [(event, data)]。"""
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def _start(c: TestClient, auto_accept: bool = False) -> list[tuple[str, dict]]:
    with c.stream(
        "POST", "/api/v1/research",
        json={"query": "LangGraph 怎么样", "auto_accept_plan": auto_accept},
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        return parse(r.read().decode())


def _feedback(c: TestClient, thread_id: str, accept: bool, feedback: str = ""):
    with c.stream(
        "POST", f"/api/v1/research/{thread_id}/feedback",
        json={"accept": accept, "feedback": feedback},
    ) as r:
        assert r.status_code == 200
        return parse(r.read().decode())


def test_review_pauses_with_plan_event(client):
    events = _start(client)
    names = [e for e, _ in events]
    assert names[0] == "start"
    assert "node_end" in names
    assert names[-1] == "interrupt"
    assert "done" not in names
    payload = events[-1][1]
    assert payload["thread_id"] == events[0][1]["thread_id"]
    assert payload["plan"]["title"] == "LangGraph 调研"
    assert [s["title"] for s in payload["plan"]["steps"]] == ["技术背景", "汇总结论"]

def test_accept_resumes_to_done(client):
    events = _start(client, auto_accept=True)
    names = [e for e, _ in events]
    assert names[0] == "start"
    assert "node_end" in names
    assert names[-1] == "done"
    assert "interrupt" not in names
    payload = events[-1][1]
    assert payload["final_report"] == "LLM成稿"


def test_reject_loops_back_to_interrupt(client, monkeypatch):
    planner = _patch_models(monkeypatch)
    thread_id = _start(client)[0][1]["thread_id"]
    assert planner.calls == 1

    events = _feedback(client, thread_id, accept=False, feedback="把第二步换成案例调研")
    names = [e for e, _ in events]
    assert names[-1] == "interrupt"  # 重规划后再次暂停
    assert planner.calls == 2  # 意见确实回到 planner


def test_auto_accept_skips_review(client):
    names = [e for e, _ in _start(client, auto_accept=True)]
    assert "interrupt" not in names
    assert names[-1] == "done"


def test_feedback_on_finished_thread_returns_409(client):
    thread_id = _start(client)[0][1]["thread_id"]
    _feedback(client, thread_id, accept=True)

    r = client.post(
        f"/api/v1/research/{thread_id}/feedback", json={"accept": True, "feedback": ""}
    )
    assert r.status_code == 409


def test_reject_without_feedback_returns_422(client):
    thread_id = _start(client)[0][1]["thread_id"]
    r = client.post(
        f"/api/v1/research/{thread_id}/feedback", json={"accept": False, "feedback": "  "}
    )
    assert r.status_code == 422


def test_token_events_streamed(tmp_path, monkeypatch):
    """token 事件来自 stream_mode="messages"：用支持流式的 fake chat model 验证。"""
    monkeypatch.setattr(settings, "CHECKPOINT_DB", str(tmp_path / "cp.sqlite"))
    _patch_models(monkeypatch)
    monkeypatch.setattr(
        researcher_mod, "get_model",
        lambda name: GenericFakeChatModel(messages=iter([AIMessage(content="研究结果")])),
    )
    monkeypatch.setattr(
        reporter_mod, "get_model",
        lambda name: GenericFakeChatModel(messages=iter([AIMessage(content="成稿内容")])),
    )

    with TestClient(app) as c:
        events = _start(c, auto_accept=True)

    tokens = [d for e, d in events if e == "token"]
    assert tokens, "应产出 token 事件"
    assert {t["node"] for t in tokens} == {"researcher", "reporter"}
    assert any("成稿内容" in t["content"] for t in tokens)
    assert events[-1][0] == "done"

