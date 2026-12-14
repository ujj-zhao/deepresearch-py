"""全局测试布景：默认掐断真实 IO 接缝（KB 路 + web 路）。

P3-3 接线后 researcher 会调 knowledge.hybrid_search（真 ES + 真嵌入器）。
单测绝不能依赖本机 ES 开没开：autouse 默认换成空结果假函数；
需要 KB 数据的用例在用例内自行 monkeypatch 覆盖（后设置的生效）。

researcher 用 `from ... import knowledge as kb` 模块引用风格，
所以 patch knowledge 模块属性即可穿透，无需逐文件打补丁。

web 路接 IQS 真引擎后同理：autouse 换成确定性假搜索（沿用 M1 mock 语义：
恒 3 条、query 回显、crc32 跨进程稳定）。注意 researcher 对 web_search 是
`from ... import web_search` 直名导入，必须 patch researcher 模块命名空间。

coordinator 接真 LLM 后同理：autouse 装假结构化链默认回 research，
存量图测试（START → coordinator）不被真模型打穿；chat 用例在用例内覆盖。

反思接缝同理：autouse 把 researcher._reflect_safe 换成恒 sufficient 的假反思，
需要反思行为的用例在用例内覆盖（_reflect_safe 自身的单测走直名导入的真函数）。

质检接缝同理：autouse 装假 quality_check 模型恒 passed，
存量图测试（reporter → quality_check）不被真模型打穿；回环用例在用例内覆盖。
"""

import zlib

import pytest
from langchain_core.tools import tool

from deepresearch.graph.nodes import coordinator as coordinator_mod
from deepresearch.graph.nodes import quality_check as quality_check_mod
from deepresearch.graph.nodes import researcher as researcher_mod
from deepresearch.service import knowledge
from deepresearch.service.schemas import CoordinatorDecision, QualityVerdict, StepReflection


@pytest.fixture(autouse=True)
def _no_real_kb(monkeypatch):
    async def _empty(query: str, top_k: int = 5) -> list[dict]:
        return []

    async def _available() -> bool:
        return True

    monkeypatch.setattr(knowledge, "hybrid_search", _empty)
    # 决策闸默认放行：否则真闸会打 ES count，KB 用例全被空库短路
    monkeypatch.setattr(knowledge, "kb_available", _available)


@pytest.fixture(autouse=True)
def _no_real_web(monkeypatch):
    @tool
    async def fake_web_search(query: str) -> list[dict]:
        """确定性假搜索：同一 query 恒返回同样 3 条结果，query 回显进内容。"""
        seed = zlib.crc32(query.encode("utf-8"))
        return [
            {
                "title": f"[mock] 关于「{query}」的资料 {i}",
                "url": f"https://example.com/mock/{seed:08x}-{i}",
                "content": f"这是针对「{query}」的模拟搜索结果 {i}，用于验证预搜索注入链路。",
                "weight": 1.0,
            }
            for i in range(1, 4)
        ]

    monkeypatch.setattr(researcher_mod, "web_search", fake_web_search)


@pytest.fixture(autouse=True)
def _no_real_coordinator(monkeypatch):
    class _FakeChain:
        def invoke(self, messages):
            return CoordinatorDecision(intent="research")

    class _FakeModel:
        def with_structured_output(self, schema, **kwargs):
            return _FakeChain()

    monkeypatch.setattr(coordinator_mod, "get_model", lambda name: _FakeModel())


@pytest.fixture(autouse=True)
def _no_real_reflection(monkeypatch):
    async def _sufficient(step, text):
        return StepReflection(sufficient=True)

    monkeypatch.setattr(researcher_mod, "_reflect_safe", _sufficient)


@pytest.fixture(autouse=True)
def _no_real_quality_check(monkeypatch):
    class _FakeChain:
        def invoke(self, messages):
            return QualityVerdict(passed=True)

    class _FakeModel:
        def with_structured_output(self, schema, **kwargs):
            return _FakeChain()

    monkeypatch.setattr(quality_check_mod, "get_model", lambda name: _FakeModel())
