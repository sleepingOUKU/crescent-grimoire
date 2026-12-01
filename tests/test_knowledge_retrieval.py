"""P3 验收测试 — 检索命中 + 降级路径（mock engine，不触网）。

覆盖:
  - 混合检索命中（BM25 + dense + rerank）
  - rerank 未配置 → RRF 分数
  - embed 模型指纹不匹配 → 纯 BM25 降级
  - 空库 / 空查询安全返回
  - KnowledgeSearchTool 经 extras 调用门面

运行: .venv\\Scripts\\python.exe -m pytest tests/test_knowledge_retrieval.py -q -s
"""

from __future__ import annotations

import asyncio
from pathlib import Path

_DIM = 8
_TERMS = ["向量", "存储", "猫", "狗", "检索", "分块", "嵌入", "查询"]


class MockEngine:
    """确定性 mock：embed 按关键词计数，rerank 按序递减分数。"""

    def __init__(self, with_rerank: bool = True, rerank_fail: bool = False):
        self.with_rerank = with_rerank
        self.rerank_fail = rerank_fail

    def has_purpose(self, purpose: str) -> bool:
        if purpose == "embedding":
            return True
        if purpose == "rerank":
            return self.with_rerank
        return False

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    async def rerank(self, query: str, documents: list[str], top_n: int = 8):
        if self.rerank_fail:
            raise RuntimeError("rerank API 故障")
        scored = [(i, round(0.9 - 0.1 * i, 4)) for i in range(len(documents))]
        return scored[:top_n]

    @staticmethod
    def _vec(text: str) -> list[float]:
        v = [float(text.count(t) + 1) for t in _TERMS]
        return v


class MockConfig:
    def __init__(self, embed_model: str = "mock-embed"):
        self._embed_model = embed_model

    def get(self, key: str, default=None):
        if key == "providers.embedding.model":
            return self._embed_model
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


_DOC_A = (
    "# 向量存储设计\n\n"
    "向量存储系统负责把文本嵌入为稠密向量并持久化到磁盘。"
    "向量检索通过归一化点积计算余弦相似度，支持高效的语义检索与召回。" * 3
)
_DOC_B = (
    "# 宠物百科\n\n"
    "猫是一种常见的宠物，性格独立，喜欢独处以保持安静，猫和狗是不同的动物。"
    "狗的忠诚度高，适合陪伴主人进行户外活动。" * 3
)


def _build(tmp_path: Path, engine: MockEngine, cfg: MockConfig):
    from crescent.capability.knowledge.knowledge_manager import KnowledgeManager
    from crescent.capability.knowledge.retriever import KnowledgeRetriever
    from crescent.storage.knowledge_store import KnowledgeStore

    store = KnowledgeStore(tmp_path / "knowledge")
    manager = KnowledgeManager(engine, cfg, store=store)
    retriever = KnowledgeRetriever(engine, cfg, store)
    manager.attach_retriever(retriever)
    return manager, retriever


def _ingest_two_docs(manager) -> None:
    async def _run():
        # 零 collection 为一等状态：摄入前必须先建库
        if not [c["name"] for c in manager.list_collections() if c["name"] == "kb"]:
            await manager.create_collection("kb", description="测试库", keywords=["向量", "宠物"])
        await manager.ingest_text("向量存储设计", _DOC_A, collection="kb")
        await manager.ingest_text("宠物百科", _DOC_B, collection="kb")

    asyncio.run(_run())


def test_hybrid_search_hit(tmp_path: Path):
    manager, _ = _build(tmp_path, MockEngine(), MockConfig())
    _ingest_two_docs(manager)

    results = asyncio.run(manager.search("向量存储是如何工作的", collection="kb"))
    assert results, "应检索到结果"
    assert results[0].title == "向量存储设计"
    assert results[0].retrieval_method == "rerank"
    assert results[0].relevance_score > 0.2


def test_search_rerank_fallback_rrf(tmp_path: Path):
    manager, _ = _build(tmp_path, MockEngine(with_rerank=False), MockConfig())
    _ingest_two_docs(manager)

    results = asyncio.run(manager.search("猫是什么样的宠物", collection="kb"))
    assert results
    assert results[0].title == "宠物百科"
    assert results[0].retrieval_method == "rrf"


def test_search_rerank_api_failure_degrades(tmp_path: Path):
    manager, _ = _build(tmp_path, MockEngine(rerank_fail=True), MockConfig())
    _ingest_two_docs(manager)

    results = asyncio.run(manager.search("向量检索", collection="kb"))
    assert results
    assert all(r.retrieval_method == "rrf" for r in results)


def test_search_dense_model_mismatch_bm25_only(tmp_path: Path):
    # 入库用 mock-embed，之后配置换成 new-model → dense 应被跳过
    manager, retriever = _build(tmp_path, MockEngine(with_rerank=False), MockConfig("mock-embed"))
    _ingest_two_docs(manager)
    retriever._config._embed_model = "new-model"  # noqa: SLF001
    retriever.invalidate()

    results = asyncio.run(manager.search("向量存储", collection="kb"))
    assert results, "BM25 仍应命中"
    assert results[0].title == "向量存储设计"


def test_search_empty_collection_and_query(tmp_path: Path):
    manager, _ = _build(tmp_path, MockEngine(), MockConfig())
    assert asyncio.run(manager.search("任意查询", collection="nowhere")) == []
    _ingest_two_docs(manager)
    assert asyncio.run(manager.search("   ", collection="kb")) == []


def test_knowledge_search_tool(tmp_path: Path):
    from crescent.capability.tool.base import ToolContext
    from crescent.capability.tool.builtins.knowledge_tools import KnowledgeSearchTool

    manager, _ = _build(tmp_path, MockEngine(), MockConfig())
    _ingest_two_docs(manager)

    ctx = ToolContext(data_dir=tmp_path, extras={
        "knowledge_manager": manager,
        "config_manager": MockConfig(),
    })
    tool = KnowledgeSearchTool()
    result = asyncio.run(tool.execute({"query": "向量存储", "collection": "kb"}, ctx))
    assert result.success
    assert "向量存储设计" in result.result

    # 未注入 manager → 明确错误
    ctx2 = ToolContext(data_dir=tmp_path, extras={})
    result2 = asyncio.run(tool.execute({"query": "x"}, ctx2))
    assert not result2.success
    assert "未启用" in (result2.error or "")
