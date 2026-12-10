"""ES 异步组件：工厂 + 幂等建索引 + bulk 写入 + 双路查询（P3 知识库）。

与 demo（scripts/es_script.py）的三点升级：
- 异步客户端（researcher 是 async 节点，全服务异步执行）
- dims 从 settings.EMBEDDING_API_DIM 读，与嵌入器同源（单一事实源）
- 查询返回统一命中契约 {id, score, content, source, seq}，供 RRF 融合消费
"""

from functools import lru_cache

from elasticsearch import AsyncElasticsearch
from elasticsearch.helpers import async_bulk

from deepresearch.core.config import settings


@lru_cache
def get_es() -> AsyncElasticsearch:
    """异步客户端工厂（学 llm.py 的 lru_cache 单例模式）。"""
    return AsyncElasticsearch(settings.ES_URL, request_timeout=settings.ES_TIMEOUT)


async def ensure_index(es: AsyncElasticsearch) -> None:
    """幂等建索引：已存在直接返回。mapping 即知识库 chunk 的表结构。"""
    if await es.indices.exists(index=settings.ES_INDEX):
        return
    await es.indices.create(
        index=settings.ES_INDEX,
        mappings={
            "properties": {
                "doc_id": {"type": "keyword"},
                "source": {"type": "keyword"},
                "seq": {"type": "integer"},  # 数值类型才能范围查询/数值排序
                "content": {"type": "text"},
                "embedding": {
                    "type": "dense_vector",
                    "dims": settings.EMBEDDING_API_DIM,  # 与嵌入器同源，改配置两边一起变
                    "index": True,
                    "similarity": "cosine",
                },
            }
        },
    )


async def bulk_chunks(es: AsyncElasticsearch, chunks: list[dict]) -> int:
    """批量写入。chunk["id"] 成为 _id（同 id 覆盖=幂等）；失败抛异常不静默。

    async_bulk 是 helpers 的独立函数，不是客户端方法；
    它把 actions 翻译成 bulk 的 NDJSON（动作行+数据行）一次发送。
    """
    actions = [
        {
            "_index": settings.ES_INDEX,
            "_id": c["id"],
            "_source": {k: v for k, v in c.items() if k != "id"},  # id 已是 _id，不必重复存
        }
        for c in chunks
    ]
    ok, errors = await async_bulk(es, actions, refresh="wait_for")
    if errors:
        raise RuntimeError(f"bulk 写入失败: {errors}")
    return ok


def _hits(resp: dict) -> list[dict]:
    """统一命中契约：RRF 消费 id 排名，content/source/seq 供注入 LLM 与溯源。"""
    return [
        {
            # 键名必须是 id：hybrid_search/kb_smoke/测试替身全按此契约消费。
            # 注意区分：_id 是 chunk id（doc_id-seq），_source.doc_id 才是文档指纹
            "id": h["_id"],
            "score": h["_score"],
            "content": h["_source"].get("content"),
            "source": h["_source"].get("source"),
            "seq": h["_source"].get("seq"),
        }
        for h in resp["hits"]["hits"]
    ]


async def search_bm25(es: AsyncElasticsearch, query: str, size: int = 10) -> list[dict]:
    """关键词路：match 分词查倒排表，BM25 打分。"""
    resp = await es.search(
        index=settings.ES_INDEX,
        query={"match": {"content": query}},
        size=size,
        source=["content", "source", "seq"],  # 排除向量回传
    )
    return _hits(resp)


async def search_knn(es: AsyncElasticsearch, vector: list[float], k: int = 10) -> list[dict]:
    """向量路：顶层 knn 参数（ES 8.x 语法，不是 OpenSearch 的 knn_vector query）。"""
    resp = await es.search(
        index=settings.ES_INDEX,
        knn={
            "field": "embedding",
            "query_vector": vector,
            "k": k,
            "num_candidates": max(100, k * 10),  # 候选池越大越准越慢
        },
        size=k,
        source=["content", "source", "seq"],
    )
    return _hits(resp)
