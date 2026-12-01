"""P3 验收测试 — 多库路由 + Retriever 跨库融合（mock engine，不触网）。

覆盖:
  - L0 短路（无库 empty / 单库 single）
  - L1 关键词命中（method=keyword）
  - 歧义查询降级 fanout 且结果跨库混合
  - 断 rerank 降级 RRF 仍跨库返回
  - 目标含不存在库时其余库正常

运行: .venv/bin/python -m pytest tests/test_knowledge_router.py -q
"""

from __future__ import annotations

import asyncio
from pathlib import Path

_DIM = 8
_TERMS = ["向量", "存储", "猫", "狗", "检索", "分块", "代码", "函数"]


class MockEngine:
    def __init__(self, with_rerank: bool = True):
        self.with_rerank = with_rerank

    def has_purpose(self, purpose: str) -> bool:
        if purpose == "embedding":
            return True
        if purpose == "rerank":
            return self.with_rerank
        return False

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float(t.count(term) + 1) for term in _TERMS] for t in texts]

    async def rerank(self, query: str, documents: list[str], top_n: int = 8):
        return [(i, round(0.9 - 0.1 * i, 4)) for i in range(len(documents))][:top_n]


class MockConfig:
    def __init__(self, route: dict | None = None):
        self._route = route or {}

    def get(self, key: str, default=None):
        if key == "providers.embedding.model":
            return "mock-embed"
        return default

    def get_knowledge_config(self) -> dict:
        route = {
            "enabled": True, "max_collections": 2, "keyword_min_score": 1.0,
            "margin": 1.5, "use_llm_fallback": True, "max_fanout": 3,
        }
        route.update(self._route)
        return {
            "enabled": True,
            "default_collection": "",
            "chunk": {"target_chars": 1000, "overlap_chars": 150, "min_chars": 120, "max_chars": 2000},
            "embed": {"batch_size": 16, "max_concurrency": 2, "max_retries": 1, "dim": _DIM, "normalize": True},
            "retrieve": {
                "dense_k": 40, "bm25_k": 40, "candidate_k": 30,
                "rerank_top_n": 6, "min_score": 0.2, "rerank_char_limit": 1200, "hybrid": True,
            },
            "output": {"max_chars_per_chunk": 600, "max_total_chars": 3000},
            "ingest": {"max_file_mb": 20, "allowed_ext": []},
            "route": route,
        }


_DOC_CODE = (
    "# 代码规范\n\n"
    "函数命名使用蛇形命名法，代码提交前必须通过静态检查与单元测试。"
    "代码评审关注可读性与边界条件处理。" * 3
)
_DOC_PET = (
    "# 宠物百科\n\n"
    "猫是一种常见的宠物，性格独立，喜欢独处以保持安静。"
    "狗的忠诚度高，适合陪伴主人进行户外活动。" * 3
)


def _build(tmp_path: Path, engine: MockEngine, cfg: MockConfig):
    from crescent.capability.knowledge.knowledge_manager import KnowledgeManager
    from crescent.capability.knowledge.retriever import KnowledgeRetriever
    from crescent.capability.knowledge.router import KnowledgeRouter
    from crescent.storage.knowledge_store import KnowledgeStore

    store = KnowledgeStore(tmp_path / "knowledge")
    manager = KnowledgeManager(engine, cfg, store=store)
    retriever = KnowledgeRetriever(engine, cfg, store)
    router = KnowledgeRouter(engine, cfg, store)
    manager.attach_retriever(retriever)
    manager.attach_router(router)
    return manager, retriever, router


def _setup_two_kbs(manager) -> None:
    async def _run():
        await manager.create_collection("code-docs", description="项目代码规范资料", keywords=["代码", "编程"])
        await manager.create_collection("pets", description="宠物饲养百科", keywords=["猫", "宠物"])
        await manager.ingest_text("代码规范", _DOC_CODE, collection="code-docs")
        await manager.ingest_text("宠物百科", _DOC_PET, collection="pets")

    asyncio.run(_run())


def test_route_empty_and_single(tmp_path: Path):
    manager, _, router = _build(tmp_path, MockEngine(), MockConfig())

    d = asyncio.run(router.route("任意问题"))
    assert d.method == "empty" and d.collections == []

    asyncio.run(manager.create_collection("only"))
    d = asyncio.run(router.route("任意问题"))
    assert d.method == "single" and d.collections == ["only"]


def test_route_keyword_hit(tmp_path: Path):
    manager, _, router = _build(tmp_path, MockEngine(), MockConfig())
    _setup_two_kbs(manager)

    d = asyncio.run(router.route("帮我看看这段代码有什么问题"))
    assert d.method == "keyword"
    assert d.collections == ["code-docs"]

    d = asyncio.run(router.route("猫喜欢吃什么"))
    assert d.method == "keyword"
    assert d.collections == ["pets"]


def test_route_disabled_fanout(tmp_path: Path):
    manager, _, router = _build(tmp_path, MockEngine(), MockConfig(route={"enabled": False}))
    _setup_two_kbs(manager)

    d = asyncio.run(router.route("随便问点什么"))
    assert d.method == "fanout"
    assert set(d.collections) == {"code-docs", "pets"}


def test_search_routed_keyword(tmp_path: Path):
    manager, _, _ = _build(tmp_path, MockEngine(), MockConfig())
    _setup_two_kbs(manager)

    results, d = asyncio.run(manager.search_routed("代码评审要关注什么"))
    assert d.method == "keyword" and d.collections == ["code-docs"]
    assert results and all(r.collection == "code-docs" for r in results)


def test_search_routed_fanout_cross_collection(tmp_path: Path):
    # MockEngine 无 classify purpose → 歧义查询降级 fanout
    manager, _, _ = _build(tmp_path, MockEngine(), MockConfig())
    _setup_two_kbs(manager)

    results, d = asyncio.run(manager.search_routed("你好呀"))
    assert d.method == "fanout"
    assert {r.collection for r in results} == {"code-docs", "pets"}


def test_search_routed_no_rerank_cross_collection(tmp_path: Path):
    # 断 rerank → RRF 降级仍跨库返回
    manager, _, _ = _build(tmp_path, MockEngine(with_rerank=False), MockConfig())
    _setup_two_kbs(manager)

    results, d = asyncio.run(manager.search_routed("猫和代码"))
    assert results
    assert all(r.retrieval_method == "rrf" for r in results)
    assert len({r.collection for r in results}) >= 2


def test_search_routed_explicit_collection(tmp_path: Path):
    manager, _, _ = _build(tmp_path, MockEngine(), MockConfig())
    _setup_two_kbs(manager)

    results, d = asyncio.run(manager.search_routed("猫", collection="pets"))
    assert d.method == "single" and d.collections == ["pets"]
    assert results and results[0].title == "宠物百科"

    # 指定不存在的库 → 空结果 + empty 决策（不抛异常）
    results, d = asyncio.run(manager.search_routed("猫", collection="ghost"))
    assert results == [] and d.method == "empty"


def test_search_with_missing_collection_skipped(tmp_path: Path):
    manager, retriever, _ = _build(tmp_path, MockEngine(), MockConfig())
    _setup_two_kbs(manager)

    # 目标含不存在库 → 跳过，其余库正常
    results = asyncio.run(retriever.search("代码", collections=["ghost", "code-docs"]))
    assert results and all(r.collection == "code-docs" for r in results)

    # 未指定任何库 → 空结果（不再伪造 default）
    assert asyncio.run(retriever.search("代码")) == []
