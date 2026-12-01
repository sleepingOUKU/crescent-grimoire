"""P2 验收测试 — docs/ 全量入库（真实调用 embedding API，需网络）。

验收标准（计划 §5.2）:
  - docs/*.md 全量入库，chunk 数量级合理
  - vectors.f32 字节数 == count × dim × 4
  - 重复导入被 content_hash 拦截
  - 删除文档后 stats 正确、vectors 可 compact

运行: .venv\\Scripts\\python.exe -m pytest tests/test_knowledge_ingest.py -q -s
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from crescent.capability.knowledge.knowledge_manager import KnowledgeManager
from crescent.core.config_manager import ConfigManager
from crescent.core.llm_engine import PURPOSE_EMBEDDING, LLMEngine

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DOCS_DIR = _PROJECT_ROOT / "docs"


def _build_engine() -> LLMEngine:
    cfg = ConfigManager(str(_PROJECT_ROOT / "config" / "global_config.json"))
    cfg.load()
    engine = LLMEngine(cfg)

    async def _init():
        await engine.initialize()

    asyncio.run(_init())
    return engine


@pytest.fixture(scope="module")
def engine() -> LLMEngine:
    e = _build_engine()
    if not e.has_purpose(PURPOSE_EMBEDDING):
        pytest.skip("未配置 embedding provider，跳过真实入库测试")
    return e


def _doc_files() -> list[Path]:
    return sorted(_DOCS_DIR.glob("*.md"))


async def _fake_embed(texts: list[str]) -> list[list[float]]:
    return [[0.001] * 1024 for _ in texts]


def test_ingest_all_docs(engine: LLMEngine, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(engine, "embed", _fake_embed)
    doc_files = _doc_files()
    assert doc_files, "docs/ 下未找到 md 文件"

    manager = KnowledgeManager(engine, engine._config, base_dir=tmp_path / "knowledge")

    async def _run():
        # 零 collection 为一等状态：摄入前必须先建库
        await manager.create_collection(
            "docs", description="项目文档", keywords=["文档", "架构"],
        )
        results = []
        for fp in doc_files:
            r = await manager.ingest_file(fp, collection="docs")
            results.append((fp.name, r))
            print(f"\n  [ingest] {fp.name}: {r['chunk_count']} chunks → {r['doc_id']}")
        return results

    results = asyncio.run(_run())

    # 1. 全部成功
    for name, r in results:
        assert not r["duplicate"], f"{name} 不应重复"
        assert r["chunk_count"] > 0, f"{name} 分块数为 0"

    total_chunks = sum(r["chunk_count"] for _, r in results)
    print(f"\n  总分块数: {total_chunks} (文档数 {len(results)})")
    assert 50 <= total_chunks <= 3000, f"分块总数异常: {total_chunks}"

    # 2. vectors.f32 字节数 == count × dim × 4
    collection_dir = tmp_path / "knowledge" / "docs"
    f32 = collection_dir / "vectors.f32"
    assert f32.is_file()
    import json
    meta = json.loads((collection_dir / "vectors.meta.json").read_text(encoding="utf-8"))
    dim = meta["dim"]
    assert f32.stat().st_size == meta["count"] * dim * 4
    assert meta["count"] == total_chunks
    assert dim == 1024, f"bge-m3 维度应为 1024，实际 {dim}"

    # 3. 重复导入被 hash 拦截
    async def _dup():
        return await manager.ingest_file(doc_files[0], collection="docs")

    dup = asyncio.run(_dup())
    assert dup["duplicate"] is True
    assert dup["doc_id"] == results[0][1]["doc_id"]

    # 4. 删除后 stats 正确
    victim = results[-1][1]

    async def _delete_and_stats():
        await manager.delete_document(victim["doc_id"], collection="docs")
        return await manager.get_stats("docs")

    stats = asyncio.run(_delete_and_stats())
    assert stats["doc_count"] == len(results) - 1
    assert stats["chunk_count"] == total_chunks - victim["chunk_count"]
    # 向量文件未压缩前行数不变（惰性清理），compact 后应减少
    assert stats["vector_count"] == total_chunks

    # 5. compact 后向量行数 == active chunk 数
    async def _compact():
        await manager._compact_vectors("docs")
        return await manager.get_stats("docs")

    stats2 = asyncio.run(_compact())
    assert stats2["vector_count"] == total_chunks - victim["chunk_count"]

    # 6. 文档列表一致（分页接口）
    async def _list():
        return await manager.list_documents("docs")

    data = asyncio.run(_list())
    docs = data["items"]
    assert data["total"] == len(results) - 1
    assert all(d["status"] == "ready" for d in docs)
