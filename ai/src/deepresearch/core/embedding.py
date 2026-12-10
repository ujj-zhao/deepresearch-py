"""嵌入接缝：Embedder Protocol + Fake/DashScope 双实现，配置切换（P3 RAG）。

接口约定：批量进批量出、保序、async（全服务异步执行，见 checkpoint.py 的教训）。
FakeEmbedder 用关键词轴生成确定性向量，测试可断言语义排序；
DashScopeEmbedder 走 OpenAI 兼容端点，单次 ≤10 条，内部分批。
原生 SDK 与 LangChain 的分界：AsyncOpenAI 构造只管连接/认证，model 在调用时传。
"""

import zlib
from functools import lru_cache
from typing import Protocol

from openai import AsyncOpenAI

from deepresearch.core.config import settings

# DashScope 兼容模式单次批量上限（官方文档：text-embedding-v4 最多 10 条）
_BATCH_SIZE = 10

# Fake 的"语义轴"：共享关键词的文本向量相近，kNN 排序可预测可断言
_FAKE_AXES = ("向量", "检索", "运维", "融合")


class Embedder(Protocol):
    """接缝：业务代码只依赖这个形状，不知道背后是 Fake 还是真模型。"""

    async def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class FakeEmbedder:
    """确定性假嵌入：关键词轴 + crc32 兜底 + 单位化，无网络无花费。"""

    def __init__(self, dims: int):
        self.dims = dims

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dims
        for i, axis in enumerate(_FAKE_AXES):
            if i < self.dims and axis in text:
                vec[i] = 1.0
        if not any(vec):
            # crc32 而非 hash()：后者受 PYTHONHASHSEED 随机化，跨进程不稳定（学 tooling.py）
            vec[zlib.crc32(text.encode("utf-8")) % self.dims] = 1.0
        norm = sum(v * v for v in vec) ** 0.5
        return [v / norm for v in vec]


class DashScopeEmbedder:
    """真嵌入：OpenAI 兼容端点，按 10 条分批、按序拼接。"""

    def __init__(self):
        self.client = AsyncOpenAI(
            api_key=settings.EMBEDDING_API_KEY,
            base_url=settings.EMBEDDING_API_BASE,
        )

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), _BATCH_SIZE):
            resp = await self.client.embeddings.create(
                model=settings.EMBEDDING_API_MODEL,
                input=texts[start : start + _BATCH_SIZE],
                dimensions=settings.EMBEDDING_API_DIM,
            )
            vectors.extend(d.embedding for d in resp.data)
        return vectors


@lru_cache
def get_embedder() -> Embedder:
    """按 EMBEDDING_PROVIDER 分发。测试切换 provider 前须 cache_clear()。"""
    if settings.EMBEDDING_PROVIDER == "fake":
        return FakeEmbedder(settings.EMBEDDING_API_DIM)
    elif settings.EMBEDDING_PROVIDER == "dashscope":
        return DashScopeEmbedder()
    else:
        raise ValueError(f"Unknown embedding provider: {settings.EMBEDDING_PROVIDER}")
