"""全局测试布景：默认掐断真实 IO 接缝。

P3-3 接线后 researcher 会调 knowledge.hybrid_search（真 ES + 真嵌入器）。
单测绝不能依赖本机 ES 开没开：autouse 默认换成空结果假函数；
需要 KB 数据的用例在用例内自行 monkeypatch 覆盖（后设置的生效）。

researcher 用 `from ... import knowledge as kb` 模块引用风格，
所以 patch knowledge 模块属性即可穿透，无需逐文件打补丁。
"""

import pytest

from deepresearch.service import knowledge


@pytest.fixture(autouse=True)
def _no_real_kb(monkeypatch):
    async def _empty(query: str, top_k: int = 5) -> list[dict]:
        return []

    monkeypatch.setattr(knowledge, "hybrid_search", _empty)
