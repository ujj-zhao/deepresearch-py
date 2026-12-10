"""POST /api/v1/ingest 契约测试：patch 服务接缝，不碰真 ES/嵌入器。

端点是薄层，测三件事：委托传参正确、响应契约、边界校验 422。
ingest.py 用模块引用（knowledge.ingest_text），patch service 模块属性即穿透。
"""

import pytest
from fastapi.testclient import TestClient

from deepresearch.core.config import settings
from deepresearch.main import app
from deepresearch.service import knowledge


@pytest.fixture
def client(tmp_path, monkeypatch):
    """独立 sqlite 检查点文件（lifespan 要初始化图）；退出时 lifespan 自动关 ES 客户端。"""
    monkeypatch.setattr(settings, "CHECKPOINT_DB", str(tmp_path / "cp.sqlite"))
    with TestClient(app) as c:
        yield c


def test_ingest_delegates_and_returns_contract(client, monkeypatch):
    received: dict = {}

    async def fake_ingest(text, source):
        received["text"], received["source"] = text, source
        return 3

    monkeypatch.setattr(knowledge, "ingest_text", fake_ingest)
    resp = client.post("/api/v1/ingest", json={"text": "资料全文", "source": "notes.md"})

    assert resp.status_code == 200
    assert resp.json() == {"chunks": 3, "source": "notes.md"}
    assert received == {"text": "资料全文", "source": "notes.md"}


@pytest.mark.parametrize(
    "body",
    [
        {"text": "", "source": "a.md"},      # 空文本：边界拦，不进服务层
        {"text": "内容", "source": ""},       # 空来源：引用无法溯源
        {"text": "内容"},                     # 缺 source
        {"source": "a.md"},                   # 缺 text
    ],
)
def test_ingest_validation_422(client, body):
    assert client.post("/api/v1/ingest", json=body).status_code == 422
