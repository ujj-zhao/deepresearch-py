from elasticsearch import Elasticsearch
from elasticsearch.helpers import bulk

es = Elasticsearch("http://127.0.0.1:9200")
print(es.info())
print(es.cluster.health())

if es.indices.exists(index="deepresearch"):
    es.indices.delete(index="deepresearch")

es.indices.create(
    index="deepresearch",
    mappings={
        "properties": {
            "doc_id": {"type": "keyword"},
            "source": {"type": "keyword"},
            "seq": {"type": "integer"},
            "content": {"type": "text"},
            "embedding": {
                "type": "dense_vector",
                "dims": 4,
                "index": True,
                "similarity": "cosine"
        }
    }
})
print(es.indices.get_mapping(index="deepresearch"))
es.index(
    index="deepresearch",
    id="doc1",
    document={
        "doc_id": "doc1",
        "source": "产品手册.md",
        "seq": 0,
        "content": "ES 支持向量检索",
        "embedding": [0.9, 0.1, 0.0, 0.1]
    },
    refresh="wait_for"
)
es.index(
    index="deepresearch",
    id="doc2",
    document={
        "doc_id": "doc2",
        "source": "产品手册.md",
        "seq": 0,
        "content": "向量数据库对比",
        "embedding": [0.8, 0.2, 0.1, 0.0]
    },
    refresh="wait_for"
)
es.index(
    index="deepresearch",
    id="doc3",
    document={
        "doc_id": "doc3",
        "source": "产品手册.md",
        "seq": 1,
        "content": "ES 集群运维",
        "embedding": [0.1, 0.0, 0.9, 0.2]
    },
    refresh="wait_for"
)

print(es.count(index = "deepresearch"))

resp1 = es.search(index="deepresearch", query={"term": {"content": "向量"}})
resp2 = es.search(index="deepresearch", query={"match": {"content": "向量"}})
resp3 = es.search(index="deepresearch", query={"term": {"source": "产品手册.md"}})
resp4 = es.search(index="deepresearch", query={"term": {"source": "产品手册"}})
print(resp1["hits"]["total"]["value"])
print(resp2["hits"]["total"]["value"])
print(resp3["hits"]["total"]["value"])
print(resp4["hits"]["total"]["value"])

hits = resp1["hits"]["hits"]
for hit in hits:
    print(hit["_id"] , hit["_score"] , hit["_source"]["content"])
# print(es.cluster.health())

resp = es.indices.analyze(index="deepresearch", text="向量检索")
print(resp["tokens"])

resp5 = es.search(
    index="deepresearch",
    knn={
        "field": "embedding",
        "query_vector": [0.1, 0.0, 0.9, 0.2],
        "k": 3,
        "num_candidates": 10
    },
    source=["content", "source"],
)
print(resp5["hits"]["total"]["value"])
hits1 = resp5["hits"]["hits"]
for hit in hits1:
    print(hit["_id"] , hit["_score"] , hit["_source"]["content"])



es.index(
    index="deepresearch",
    id="doc4",
    document={
        "doc_id": "doc4",
        "source": "产品手册.md",
        "seq": 0,
        "content": "RRF 融合两路排名",
        "embedding": [0.5, 0.5, 0.5, 0.5]
    }
)

resp6 = es.search(index="deepresearch", query={"match": {"content": "RRF"}})
print("refresh 前命中:", resp6["hits"]["total"]["value"])

es.indices.refresh(index="deepresearch")

resp7 = es.search(index="deepresearch", query={"match": {"content": "RRF"}})
print("refresh 后命中:", resp7["hits"]["total"]["value"])


actions = [
    {"_index": "deepresearch", "_id": "doc5", "_source": {
        "doc_id": "doc5",
        "source": "ES 检索方案.md",
        "seq": 0,
        "content": "RRF 计算",
        "embedding": [0.9, 0.5, 0.7, 0.8]
    }},
    {
        "_index": "deepresearch",
        "_id": "doc6",
        "_source": {
            "doc_id": "doc6",
            "source": "ES 检索方案.md",
            "seq": 1,
            "content": "切分策略",
            "embedding": [0.7, 0.8, 0.9, 0.7]
        }
    },
    {
        "_index": "deepresearch",
        "_id": "doc7",
        "_source": {
            "doc_id": "doc7",
            "source": "ES 检索方案.md",
            "seq": 2,
            "content": "ES 双向量检索",
            "embedding": [0.7, 0.8, 0.9, 0.7]
        }
    }
]
ok, errors = bulk(es, actions, refresh="wait_for")
print(ok)
print(errors)

print(es.count(index = "deepresearch"))
