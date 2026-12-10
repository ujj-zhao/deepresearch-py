"""knowledge 服务契约测试：全 monkeypatch，不碰真 ES/网络。

坑位提醒：knowledge.py 用 from-import 拷贝了引用，
monkeypatch 必须打 knowledge 命名空间里的名字，打 core.es 原名无效。
"""

import hashlib

import pytest

from deepresearch.core.embedding import FakeEmbedder
from deepresearch.service import knowledge

# conftest 的 autouse 默认把 hybrid_search 换成空假函数（保护其他测试不碰真 ES）；
# 本文件要测真实融合逻辑，在模块导入时（fixture 运行前）捕获原函数，用例内恢复。
_REAL_HYBRID = knowledge.hybrid_search


class _StubES:
    """记录 delete_by_query 调用的假客户端。"""

    def __init__(self):
        self.deleted: list[dict] = []

    async def delete_by_query(self, **kwargs):
        self.deleted.append(kwargs)


@pytest.fixture
def env(monkeypatch):
    """统一布景：假 ES + 假 bulk + Fake 嵌入器，返回记录器。"""
    stub = _StubES()
    recorded: dict = {"chunks": None}

    async def fake_ensure_index(es):
        return None

    async def fake_bulk(es, chunks):  # 契约：bulk_chunks(es, chunks) 两参
        recorded["chunks"] = chunks
        return len(chunks)

    monkeypatch.setattr(knowledge, "get_es", lambda: stub)
    monkeypatch.setattr(knowledge, "ensure_index", fake_ensure_index)
    monkeypatch.setattr(knowledge, "bulk_chunks", fake_bulk)
    monkeypatch.setattr(knowledge, "get_embedder", lambda: FakeEmbedder(8))
    return {"es": stub, "recorded": recorded}


def test_ingest_chunk_contract(env):
    """切分→嵌入→组装：id 格式、seq、source、维度、doc_id 指纹全对。"""
    import asyncio

    text = "这是第一段内容。" * 80  # 640 字 > chunk_size 500，必切多块
    n = asyncio.run(knowledge.ingest_text(text, "a.md"))
    chunks = env["recorded"]["chunks"]

    assert n >= 2 and n == len(chunks)
    doc_id = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    for i, c in enumerate(chunks):
        assert c["id"] == f"{doc_id}-{i}"
        assert c["doc_id"] == doc_id
        assert c["seq"] == i
        assert c["source"] == "a.md"
        assert len(c["embedding"]) == 8
    # 清场：按 doc_id 精确删除旧 chunk
    assert env["es"].deleted[0]["query"] == {"term": {"doc_id": doc_id}}


def test_ingest_same_text_same_doc_id(env):
    """幂等根基：同内容两次 ingest，doc_id 一致（覆盖而非重复）。"""
    import asyncio

    asyncio.run(knowledge.ingest_text("短文本。", "a.md"))
    first = env["recorded"]["chunks"][0]["doc_id"]
    asyncio.run(knowledge.ingest_text("短文本。", "a.md"))
    second = env["recorded"]["chunks"][0]["doc_id"]
    assert first == second


def test_ingest_empty_text(env):
    """空文本 → 0 块，不产生垃圾数据。"""
    import asyncio

    assert asyncio.run(knowledge.ingest_text("", "a.md")) == 0


def _hit(doc_id: str) -> dict:
    return {"id": doc_id, "score": 1.0, "content": f"内容-{doc_id}",
            "source": "s.md", "seq": 0}


def test_hybrid_fusion_order_and_backfill(env, monkeypatch):
    """双路→RRF→top_k：顺序=融合排名，content 正确回填，kNN 收到的是向量。"""
    import asyncio

    received: dict = {}

    async def fake_bm25(es, query, size):
        return [_hit(x) for x in ["a", "b", "c", "d"]]

    async def fake_knn(es, vector, k):
        received["vector"] = vector
        return [_hit(x) for x in ["b", "d", "a", "e"]]

    monkeypatch.setattr(knowledge, "hybrid_search", _REAL_HYBRID)  # 恢复真函数
    monkeypatch.setattr(knowledge, "search_bm25", fake_bm25)
    monkeypatch.setattr(knowledge, "search_knn", fake_knn)

    result = asyncio.run(knowledge.hybrid_search("向量检索", top_k=3))

    # kNN 路必须收到查询向量（list[float]），不是查询字符串
    assert isinstance(received["vector"], list), "search_knn 应收到嵌入后的查询向量"
    # L4 手算：b(2,1) > a(1,3) > d(4,2) > c(3,-) > e(-,4)
    assert [h["id"] for h in result] == ["b", "a", "d"]
    assert result[0]["content"] == "内容-b"  # 详情回填
    assert len(result) == 3
