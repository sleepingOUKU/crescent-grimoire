"""P4 验收测试 — 知识库管理 API（独立 FastAPI app + mock engine，不触网）。

运行: .venv\\Scripts\\python.exe -m pytest tests/test_knowledge_api.py -q
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from crescent.capability.knowledge.knowledge_manager import KnowledgeManager
from crescent.capability.knowledge.retriever import KnowledgeRetriever
from crescent.storage.knowledge_store import KnowledgeStore
from crescent.web.dependencies import AppDependencies, set_deps
from crescent.web.routers.knowledge import router as knowledge_router

_DIM = 8
_TERMS = ["向量", "存储", "猫", "狗", "检索", "分块", "嵌入", "查询"]


class MockEngine:
    def has_purpose(self, purpose: str) -> bool:
        return purpose in ("embedding", "rerank")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float(t.count(term) + 1) for term in _TERMS] for t in texts]

    async def rerank(self, query: str, documents: list[str], top_n: int = 8):
        return [(i, round(0.9 - 0.1 * i, 4)) for i in range(len(documents))][:top_n]


class MockConfig:
    def get(self, key: str, default=None):
        if key == "providers.embedding.model":
            return "mock-embed"
        return default

    def get_knowledge_config(self) -> dict:
        return {
            "enabled": True,
            "default_collection": "default",
            "chunk": {
                "target_chars": 1000, "overlap_chars": 150, "min_chars": 120, "max_chars": 2000,
            },
            "embed": {
                "batch_size": 16, "max_concurrency": 2, "max_retries": 1,
                "dim": _DIM, "normalize": True,
            },
            "retrieve": {
                "dense_k": 40, "bm25_k": 40, "candidate_k": 30,
                "rerank_top_n": 6, "min_score": 0.2,
                "rerank_char_limit": 1200, "hybrid": True,
            },
            "output": {"max_chars_per_chunk": 600, "max_total_chars": 3000},
            "ingest": {"max_file_mb": 20, "allowed_ext": []},
        }


@pytest.fixture
async def client(tmp_path):
    cfg = MockConfig()
    store = KnowledgeStore(tmp_path / "knowledge")
    manager = KnowledgeManager(MockEngine(), cfg, store=store)
    retriever = KnowledgeRetriever(MockEngine(), cfg, store)
    manager.attach_retriever(retriever)
    # 零 collection 为一等状态：摄入前必须先建库
    await manager.create_collection(
        "kb", description="测试知识库", keywords=["向量", "测试"],
    )

    app = FastAPI()
    app.include_router(knowledge_router)
    set_deps(AppDependencies(knowledge_manager=manager, config_manager=cfg))

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


_DOC_TEXT = (
    "# 向量存储\n\n"
    "向量存储系统负责把文本嵌入为稠密向量并持久化到磁盘，支持语义检索。" * 3
)


@pytest.mark.asyncio
async def test_full_lifecycle(client: AsyncClient):
    # 初始为空
    r = await client.get("/api/knowledge/collections")
    assert r.status_code == 200

    # 文本摄入
    r = await client.post("/api/knowledge/documents/text", json={
        "title": "向量存储", "text": _DOC_TEXT, "collection": "kb",
    })
    assert r.status_code == 200
    data = r.json()
    assert data["duplicate"] is False
    assert data["chunk_count"] >= 1
    doc_id = data["doc_id"]

    # 重复摄入被拦截
    r = await client.post("/api/knowledge/documents/text", json={
        "title": "向量存储2", "text": _DOC_TEXT, "collection": "kb",
    })
    assert r.json()["duplicate"] is True

    # 文档列表（分页结构）
    r = await client.get("/api/knowledge/documents?collection=kb")
    data = r.json()
    assert data["total"] == 1 and data["items"][0]["status"] == "ready"

    # 分页参数
    r = await client.get("/api/knowledge/documents?collection=kb&page=1&page_size=10")
    data = r.json()
    assert data["page"] == 1 and data["page_size"] == 10 and len(data["items"]) == 1

    # 文档详情（含 raw 原文）
    r = await client.get(f"/api/knowledge/documents/{doc_id}?collection=kb")
    detail = r.json()
    assert detail["doc_id"] == doc_id
    assert detail["raw"] and detail["raw_truncated"] is False

    # 统计
    r = await client.get("/api/knowledge/stats?collection=kb")
    stats = r.json()
    assert stats["doc_count"] == 1
    assert stats["chunk_count"] >= 1
    assert stats["vector_count"] == stats["chunk_count"]

    # 集合概览包含 kb
    r = await client.get("/api/knowledge/collections")
    names = [c["collection"] for c in r.json()["collections"]]
    assert "kb" in names

    # 检索
    r = await client.post("/api/knowledge/search", json={"query": "向量存储", "collection": "kb"})
    assert r.status_code == 200
    sr = r.json()
    assert sr["count"] >= 1
    assert sr["results"][0]["title"] == "向量存储"

    # 删除
    r = await client.delete(f"/api/knowledge/documents/{doc_id}?collection=kb&compact=true")
    assert r.json()["deleted"] is True

    r = await client.get("/api/knowledge/stats?collection=kb")
    stats = r.json()
    assert stats["doc_count"] == 0
    assert stats["chunk_count"] == 0
    assert stats["vector_count"] == 0


@pytest.mark.asyncio
async def test_upload_file(client: AsyncClient):
    content = "# 上传测试\n\n" + "这是一个通过上传接口摄入的文档，用于验证 multipart 流程。" * 5
    files = {"file": ("test_upload.md", content.encode("utf-8"), "text/markdown")}
    r = await client.post(
        "/api/knowledge/documents/upload?collection=kb", files=files,
    )
    assert r.status_code == 200
    assert r.json()["chunk_count"] >= 1


@pytest.mark.asyncio
async def test_collection_lifecycle(client: AsyncClient):
    # 新建库
    r = await client.post("/api/knowledge/collections", json={
        "name": "kb2", "description": "项目代码资料", "keywords": ["代码"],
    })
    assert r.status_code == 200
    assert r.json()["name"] == "kb2"

    # 重名 → 409
    r = await client.post("/api/knowledge/collections", json={"name": "kb2"})
    assert r.status_code == 409

    # 列表含元数据
    r = await client.get("/api/knowledge/collections")
    entries = {c["collection"]: c for c in r.json()["collections"]}
    assert entries["kb2"]["description"] == "项目代码资料"
    assert entries["kb2"]["keywords"] == ["代码"]
    assert r.json()["default_collection"] == ""

    # 删除库
    r = await client.delete("/api/knowledge/collections/kb2")
    assert r.json()["deleted"] is True
    r = await client.get("/api/knowledge/collections")
    assert "kb2" not in [c["collection"] for c in r.json()["collections"]]

    # 删除不存在的库 → 404
    r = await client.delete("/api/knowledge/collections/nope")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_validation_errors(client: AsyncClient):
    # 空文本 → 400
    r = await client.post("/api/knowledge/documents/text", json={"title": "x", "text": "   "})
    assert r.status_code == 400

    # 非法 collection 名 → 400
    r = await client.post("/api/knowledge/documents/text", json={
        "title": "x", "text": "内容足够长的文本。" * 20, "collection": "../evil",
    })
    assert r.status_code == 400

    # 不传 collection → 400（不再伪造 default）
    r = await client.post("/api/knowledge/documents/text", json={
        "title": "x", "text": "内容足够长的文本。" * 20,
    })
    assert r.status_code == 400
    assert "未指定知识库" in r.json()["detail"]

    # 摄入不存在的库 → 404
    r = await client.post("/api/knowledge/documents/text", json={
        "title": "x", "text": "内容足够长的文本。" * 20, "collection": "ghost",
    })
    assert r.status_code == 404

    # 删除不存在的文档 → 400
    r = await client.delete("/api/knowledge/documents/doc_nonexistent?collection=kb")
    assert r.status_code == 400
