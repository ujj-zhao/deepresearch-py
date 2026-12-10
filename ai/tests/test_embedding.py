"""嵌入接缝契约测试：不依赖网络（学 test_tooling.py 风格：同步函数 + asyncio.run）。"""

import asyncio

import pytest

from deepresearch.core.config import settings
from deepresearch.core.embedding import DashScopeEmbedder, FakeEmbedder, get_embedder


def _embed(embedder, texts):
    return asyncio.run(embedder.embed_texts(texts))


def _dot(u, v):
    """单位向量的 cosine 相似度 = 点积。"""
    return sum(x * y for x, y in zip(u, v))


def test_deterministic_for_same_text():
    """契约一：同文本两次调用，向量逐位相等。"""
    e = FakeEmbedder(8)
    assert _embed(e, ["ES 支持向量检索"]) == _embed(e, ["ES 支持向量检索"])


def test_dims_respected():
    """契约二：每条向量长度 == dims（含无关键词走 crc32 兜底的文本）。"""
    e = FakeEmbedder(8)
    vecs = _embed(e, ["向量检索", "一段完全没有关键词的文本"])
    assert all(len(v) == 8 for v in vecs)


def test_batch_count_and_order():
    """契约三：N 条进 N 条出，且与单条调用结果一致（保序）。"""
    e = FakeEmbedder(8)
    texts = ["向量", "检索", "运维"]
    vecs = _embed(e, texts)
    assert len(vecs) == 3
    assert vecs[0] == _embed(e, ["向量"])[0]
    assert vecs[2] == _embed(e, ["运维"])[0]


def test_semantic_similarity_property():
    """契约四：共享关键词的文本更相近——Fake 的"语义"可断言。"""
    e = FakeEmbedder(8)
    a, b, c = _embed(e, ["ES 支持向量检索", "向量数据库对比", "ES 集群运维"])
    assert _dot(a, b) > _dot(a, c)


def test_factory_dispatch(monkeypatch):
    """契约五：工厂按 provider 分发；lru_cache 须 cache_clear 才切得动。"""
    get_embedder.cache_clear()
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "fake")
    assert isinstance(get_embedder(), FakeEmbedder)

    get_embedder.cache_clear()
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "dashscope")
    monkeypatch.setattr(settings, "EMBEDDING_API_KEY", "sk-test")  # 构造需要非空 key
    assert isinstance(get_embedder(), DashScopeEmbedder)

    get_embedder.cache_clear()
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "nope")
    with pytest.raises(ValueError):
        get_embedder()
    get_embedder.cache_clear()
