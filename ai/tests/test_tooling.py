"""IQS web_search 契约测试：httpx.MockTransport 注入假响应，零真实网络。

覆盖六件事：
1. 契约翻译：pageItems → {title, url, content, weight}，weight = 2*rerankScore - 1
2. 边界防御：mainText 缺失回退 snippet / content 定长截断 / pageItems 缺失或为空
3. 重试语义：前两次失败第三次成功（共 3 次请求、间隔 500ms）；耗尽返回 [] 不抛
4. 请求形状：query / engineType / numResults / rerankScore 开关 / Bearer 鉴权头
5. query 超长截断（IQS 硬限制 500 字符）
6. 权重闸纯函数：>= 边界 / 缺 weight 中性 / 保序 / 滤空不回填

注入手法：tooling 在函数体内自建 httpx.AsyncClient，无 transport 参数可传，
故 monkeypatch AsyncClient 为带 MockTransport 的工厂（真类在模块导入时先捕获）。
"""

import asyncio
import json

import httpx
import pytest

from deepresearch.core.config import settings
from deepresearch.core.tooling import RESULT_KEYS, filter_by_weight, web_search

_RealAsyncClient = httpx.AsyncClient  # 必须在 patch 前捕获真类


def _install_transport(monkeypatch, handler) -> list[httpx.Request]:
    """把 AsyncClient 换成假传输工厂；记录全部请求供断言，返回请求列表。"""
    requests: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    transport = httpx.MockTransport(recording_handler)

    def factory(**kwargs):
        return _RealAsyncClient(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setattr(settings, "IQS_API_KEY", "test-key")
    return requests


def _item(**overrides) -> dict:
    """IQS pageItems 单条的最小真实形状（键名照官方文档）。"""
    base = {
        "title": "云计算产业盛会",
        "link": "https://example.com/a",
        "snippet": "动态摘要",
        "mainText": "网页全正文",
        "rerankScore": 0.75,
    }
    base.update(overrides)
    return base


def _ok(items: list[dict]):
    return lambda request: httpx.Response(200, json={"pageItems": items})


def _search(query: str = "云栖大会") -> list[dict]:
    return asyncio.run(web_search.ainvoke({"query": query}))


# ── 契约翻译 ────────────────────────────────────────────────────────


def test_contract_mapping(monkeypatch):
    """link→url、mainText→content、rerankScore→weight，键集恰为 RESULT_KEYS。"""
    _install_transport(monkeypatch, _ok([_item()]))
    results = _search()

    assert len(results) == 1
    r = results[0]
    assert set(r) == set(RESULT_KEYS)
    assert r["title"] == "云计算产业盛会"
    assert r["url"] == "https://example.com/a"
    assert r["content"] == "网页全正文"
    assert r["weight"] == pytest.approx(0.5)  # 2*0.75-1


def test_missing_rerank_score_weight_zero(monkeypatch):
    """rerankScore 可空：缺失时 weight 取中性 0.0，不炸 KeyError。"""
    _install_transport(monkeypatch, _ok([_item(rerankScore=None)]))
    assert _search()[0]["weight"] == 0.0


# ── 边界防御 ────────────────────────────────────────────────────────


def test_maintext_missing_falls_back_to_snippet(monkeypatch):
    _install_transport(monkeypatch, _ok([_item(mainText=None)]))
    assert _search()[0]["content"] == "动态摘要"


def test_both_texts_missing_content_empty(monkeypatch):
    _install_transport(monkeypatch, _ok([_item(mainText=None, snippet=None)]))
    assert _search()[0]["content"] == ""


def test_content_truncated_to_1500(monkeypatch):
    """mainText 最长 3000 字符，截断防上下文爆炸（P5 预算雏形）。"""
    _install_transport(monkeypatch, _ok([_item(mainText="长" * 3000)]))
    assert len(_search()[0]["content"]) == 1500


def test_empty_or_missing_page_items(monkeypatch):
    _install_transport(monkeypatch, _ok([]))
    assert _search() == []

    _install_transport(monkeypatch, lambda req: httpx.Response(200, json={}))
    assert _search() == []


# ── 重试语义 ────────────────────────────────────────────────────────


@pytest.fixture
def _no_sleep(monkeypatch):
    """掐掉重试间隔的真实等待，记录间隔值供断言。"""
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return sleeps


def test_retry_then_success(monkeypatch, _no_sleep):
    """前两次 500、第三次成功：共 3 次请求，间隔 500ms（对照原版）。"""
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(500, json={"error": "server busy"})
        return httpx.Response(200, json={"pageItems": [_item()]})

    requests = _install_transport(monkeypatch, flaky)
    results = _search()

    assert len(results) == 1
    assert len(requests) == 3
    assert _no_sleep == [0.5, 0.5]  # 最后一次成功不再 sleep


def test_retries_exhausted_returns_empty(monkeypatch, _no_sleep):
    """三次全失败：降级为空列表不抛异常（与 KB 路降级哲学一致）。"""
    requests = _install_transport(
        monkeypatch, lambda req: httpx.Response(503, json={"error": "unavailable"})
    )
    assert _search() == []
    assert len(requests) == 3


def test_network_error_also_retries(monkeypatch, _no_sleep):
    """连接级错误（非 HTTP 状态码）同样走重试：ConnectError 是 HTTPError 子类。"""

    def boom(request):
        raise httpx.ConnectError("connection refused", request=request)

    requests = _install_transport(monkeypatch, boom)
    assert _search() == []
    assert len(requests) == 3


# ── 请求形状 ────────────────────────────────────────────────────────


def test_request_shape_and_auth(monkeypatch):
    """请求体与鉴权头符合 IQS UnifiedSearch 契约。"""
    requests = _install_transport(monkeypatch, _ok([_item()]))
    _search("杭州美食")

    req = requests[0]
    assert req.method == "POST"
    assert str(req.url) == settings.IQS_API_URL
    assert req.headers["Authorization"] == "Bearer test-key"

    body = json.loads(req.content)
    assert body["query"] == "杭州美食"
    assert body["engineType"] == settings.IQS_ENGINE_TYPE
    assert body["advancedParams"]["numResults"] == settings.IQS_NUM_RESULTS
    assert body["contents"]["mainText"] is True
    assert body["contents"]["rerankScore"] is True  # 关了它 weight 恒 0.0


def test_long_query_truncated_to_500(monkeypatch):
    """IQS 硬限制 query ≤ 500 字符：超长任务卡在引擎边界截断，不泄漏给 researcher。"""
    requests = _install_transport(monkeypatch, _ok([_item()]))
    _search("长" * 600)
    assert len(json.loads(requests[0].content)["query"]) == 500


# ── 权重闸（P4 信息过滤，纯函数手算用例）────────────────────────────


def test_filter_boundary_keeps_equal():
    """>= 语义：等于阈值保留，低于丢弃。"""
    results = [{"weight": 0.0}, {"weight": -0.01}, {"weight": 0.5}]
    assert filter_by_weight(results, 0.0) == [{"weight": 0.0}, {"weight": 0.5}]


def test_filter_missing_weight_neutral():
    """缺 weight 按中性 0.0：默认阈值不误杀，收紧阈值则过滤。"""
    assert filter_by_weight([{"title": "x"}], 0.0) == [{"title": "x"}]
    assert filter_by_weight([{"title": "x"}], 0.1) == []


def test_filter_preserves_order():
    """保序是硬契约：researcher 的顺序确定性罩着这里，过滤不许重排。"""
    results = [{"weight": 0.9, "id": 1}, {"weight": 0.2, "id": 2}, {"weight": 0.8, "id": 3}]
    assert [r["id"] for r in filter_by_weight(results, 0.5)] == [1, 3]


def test_filter_empty_and_all_out():
    """空进空出；全滤空返回 []（不回填，退回未过滤等于闸不存在）。"""
    assert filter_by_weight([], 0.0) == []
    assert filter_by_weight([{"weight": -0.5}], 0.0) == []
