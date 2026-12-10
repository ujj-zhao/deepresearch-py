"""rrf_fuse 契约测试：L4 手算例复现 + 边界性质（纯函数，无网络无 ES）。"""

from deepresearch.service.knowledge import rrf_fuse


def test_l4_hand_example():
    """L4 手算器复现：doc2 靠双路共识夺冠；doc3/doc5 同分按 id 定序。"""
    rankings = [["doc1", "doc2", "doc4", "doc3"], ["doc2", "doc4", "doc1", "doc5"]]
    result = rrf_fuse(rankings)
    ids = [doc_id for doc_id, _ in result]
    assert ids == ["doc2", "doc1", "doc4", "doc3", "doc5"]
    assert result[0][1] == 1 / 62 + 1 / 61  # doc2: BM25 第2 + kNN 第1


def test_single_list_preserves_order():
    """单路输入：1/(k+rank) 单调递减，原序不变。"""
    result = rrf_fuse([["a", "b", "c"]])
    assert [doc_id for doc_id, _ in result] == ["a", "b", "c"]


def test_empty_input():
    """空输入 → 空输出，无需特判。"""
    assert rrf_fuse([]) == []


def test_consensus_beats_single_list_champion():
    """共识 > 偏科：两路都第 2 的 b，赢过只上一路第 1 的 x/y。"""
    result = rrf_fuse([["x", "b"], ["y", "b"]])
    assert result[0][0] == "b"


def test_deterministic():
    """同输入两次调用，结果逐位相等。"""
    rankings = [["a", "b"], ["b", "c"]]
    assert rrf_fuse(rankings) == rrf_fuse(rankings)
