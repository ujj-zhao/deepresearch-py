"""知识库服务：RRF 融合（站 E 再补 ingest 与混合检索编排）。"""

import asyncio
import hashlib

from langchain_text_splitters import RecursiveCharacterTextSplitter

from deepresearch.core.config import settings
from deepresearch.core.embedding import get_embedder
from deepresearch.core.es import bulk_chunks, ensure_index, get_es, search_bm25, search_knn


def rrf_fuse(rankings: list[list[str]], k: int = 60) -> list[tuple[str, float]]:
    """多路排名 → 融合排名（Reciprocal Rank Fusion）。

    score(d) = Σ 每路 1/(k + rank)；缺席某路不计；同分按 id 升序保证确定性。
    纯函数：无 I/O、无配置依赖，同输入必同输出（L4 手算器的代码化）。
    """
    scores: dict[str, float] = {}
    for ranking in rankings:  # 外层 Σ：每一路
        for rank, doc_id in enumerate(ranking, start=1):  # 名次从 1 开始
            scores[doc_id] = scores.get(doc_id, 0.0) + 1 / (k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


async def ingest_text(text: str, source: str) -> int:
    """将文本转换为向量并索引到 ES 中"""

    # 切分
    separators: list[str] = ["\n\n", "\n", "。", "！", "？", " ", ""]
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=500, chunk_overlap=50, separators=separators
    )
    pieces = splitter.split_text(text)

    # 生成 doc_id
    doc_id = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    #清理
    es = get_es()
    await ensure_index(es)
    await es.delete_by_query(index=settings.ES_INDEX,
                            query={"term": {"doc_id": doc_id}}, refresh=True)

    # 嵌入向量
    vectors = await get_embedder().embed_texts(pieces)

    # 批量索引
    chunks = [
        {
            "id": f"{doc_id}-{i}",
            "doc_id": doc_id,
            "source": source,
            "seq": i,
            "content": t,
            "embedding": v,
        }
        for i, (t, v) in enumerate(zip(pieces, vectors))
    ]

    await bulk_chunks(es, chunks)
    return len(chunks)


async def hybrid_search(query: str, top_k: int = 10) -> list[dict]:
    """混合检索：BM25 + kNN 双路并行召回 → RRF 融合 → top_k 详情回填。"""
    es = get_es()
    qvec = (await get_embedder().embed_texts([query]))[0]
    # BM25 检索 和 KNN 检索 并行
    bm25, knn = await asyncio.gather(
        search_bm25(es, query, top_k),
        search_knn(es, qvec, top_k),
    )
    lookup = {h["id"]: h for h in bm25 + knn}
    fused = rrf_fuse([[h["id"] for h in bm25], [h["id"] for h in knn]])
    return [lookup[doc_id] for doc_id, _ in fused[:top_k]]


