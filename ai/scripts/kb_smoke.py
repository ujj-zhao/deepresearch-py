"""知识库冒烟：串起 es.py + embedding.py 的写入链路与双路召回（站 C 验收）。

运行：uv run python scripts/kb_smoke.py
可重复执行：同 _id 覆盖写，count 不涨（幂等）。
"""

import asyncio

from deepresearch.core.config import settings
from deepresearch.core.embedding import FakeEmbedder
from deepresearch.core.es import bulk_chunks, ensure_index, get_es, search_bm25, search_knn


async def main():
    es = get_es()
    try:
        await ensure_index(es)
        # 维度必须与 mapping 同源（都读 settings），否则 ES 拒收——demo 的 400 教训
        embedder = FakeEmbedder(settings.EMBEDDING_API_DIM)

        texts = ["ES 支持向量检索", "ES 集群运维"]
        vectors = await embedder.embed_texts(texts)
        chunks = [
            {
                "id": f"smoke-{i}",
                "doc_id": f"smoke-{i}",
                "source": "冒烟.md",
                "seq": i,
                "content": t,
                "embedding": v,
            }
            for i, (t, v) in enumerate(zip(texts, vectors))
        ]
        print("bulk 写入:", await bulk_chunks(es, chunks))

        bm25 = await search_bm25(es, "向量检索")
        print("BM25 命中:", [(h["id"], round(h["score"], 4)) for h in bm25])

        # 查询文本过同一个嵌入器——入库与查询必须在同一向量空间
        qvec = (await embedder.embed_texts(["向量检索"]))[0]
        knn = await search_knn(es, qvec)
        print("kNN 命中:", [(h["id"], round(h["score"], 4)) for h in knn])

        print("count:", (await es.count(index=settings.ES_INDEX))["count"])
    finally:
        await es.close()  # 连接池显式关闭，try/finally 保证异常时也关


asyncio.run(main())
