"""知识库存储层验收测试（P1）。

覆盖:
  - utils/file_lock 跨平台加锁/解锁（Windows msvcrt / Unix fcntl）
  - VectorStore: 写 100 条随机向量 → 读回 bit-perfect → 余弦 top-k 与手算一致
  - VectorStore: compact 重排行号
  - KnowledgeStore: 文档/分块元数据 RMW 落盘
"""

from __future__ import annotations

import asyncio

import numpy as np
import pytest

from crescent.models.knowledge import KnowledgeChunk, KnowledgeDocument
from crescent.storage.knowledge_store import KnowledgeStore
from crescent.storage.vector_store import VectorStore
from crescent.utils.file_lock import lock_file, unlock_file

# ── file_lock ─────────────────────────────────────────────


def test_file_lock_basic(tmp_path):
    """Windows 下 msvcrt 加锁/解锁不抛异常；连续加解锁无死锁。"""
    fp = tmp_path / "lock_test.bin"
    fp.write_bytes(b"x")
    with fp.open("r+b") as f:
        lock_file(f)
        unlock_file(f)
        lock_file(f)
        unlock_file(f)


def test_file_lock_append_integrity(tmp_path):
    """并发追加写文件锁保护下行完整性。"""
    fp = tmp_path / "append_test.txt"

    async def _writer(n: int):
        for i in range(20):
            line = f"w{n}-line{i}\n"

            def _append(line=line):
                with fp.open("a", encoding="utf-8") as f:
                    lock_file(f)
                    try:
                        f.write(line)
                        f.flush()
                    finally:
                        unlock_file(f)

            await asyncio.to_thread(_append)

    async def _run():
        await asyncio.gather(_writer(1), _writer(2))

    asyncio.run(_run())
    lines = fp.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 40
    assert all(line.startswith(("w1-", "w2-")) for line in lines)


# ── VectorStore ───────────────────────────────────────────


DIM = 8  # 测试用小维度


@pytest.fixture
def vector_store(tmp_path):
    return VectorStore(tmp_path / "col", dim=DIM, model="test-model")


def test_vector_store_roundtrip_bit_perfect(vector_store):
    """写 100 条随机向量 → 读回 bit-perfect。"""
    rng = np.random.default_rng(42)
    vecs = rng.standard_normal((100, DIM)).astype(np.float32)

    async def _run():
        start, n = await vector_store.append(vecs)
        assert start == 0 and n == 100
        matrix = await vector_store.load()
        assert matrix.shape == (100, DIM)
        np.testing.assert_array_equal(np.asarray(matrix), vecs)
        assert await vector_store.count() == 100
        meta = await vector_store.load_meta()
        assert meta["count"] == 100
        assert meta["model"] == "test-model"

    asyncio.run(_run())


def test_vector_store_topk_matches_manual(vector_store):
    """余弦 top-k 与手算一致（归一化向量点积即余弦）。"""
    rng = np.random.default_rng(7)
    vecs = rng.standard_normal((50, DIM)).astype(np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    query = rng.standard_normal(DIM).astype(np.float32)
    query /= np.linalg.norm(query)

    async def _run():
        await vector_store.append(vecs)
        results = await vector_store.search(query, top_k=5)
        # 手算
        scores = vecs @ query
        manual_top = np.argsort(-scores)[:5]
        assert [r for r, _ in results] == [int(i) for i in manual_top]
        for row, score in results:
            assert score == pytest.approx(float(scores[row]), rel=1e-5)
        # 降序
        score_list = [s for _, s in results]
        assert score_list == sorted(score_list, reverse=True)

    asyncio.run(_run())


def test_vector_store_append_increments_row(vector_store):
    """多次 append 行号递增、meta count 正确。"""

    async def _run():
        rng = np.random.default_rng(1)
        v1 = rng.standard_normal((10, DIM)).astype(np.float32)
        v2 = rng.standard_normal((5, DIM)).astype(np.float32)
        start1, _ = await vector_store.append(v1)
        start2, n2 = await vector_store.append(v2)
        assert start1 == 0
        assert start2 == 10
        assert n2 == 5
        matrix = await vector_store.load()
        assert matrix.shape == (15, DIM)
        np.testing.assert_array_equal(np.asarray(matrix[10:15]), v2)

    asyncio.run(_run())


def test_vector_store_dim_mismatch_rejected(vector_store):
    """维度不匹配时拒绝写入。"""

    async def _run():
        with pytest.raises(ValueError, match="维度不匹配"):
            await vector_store.append([[1.0, 2.0, 3.0]])

    asyncio.run(_run())


def test_vector_store_compact_remaps(vector_store):
    """compact 仅保留指定行并重排行号。"""
    rng = np.random.default_rng(3)
    vecs = rng.standard_normal((10, DIM)).astype(np.float32)

    async def _run():
        await vector_store.append(vecs)
        mapping = await vector_store.compact(keep_rows=[9, 2, 5])
        assert mapping == {2: 0, 5: 1, 9: 2}
        matrix = await vector_store.load()
        assert matrix.shape == (3, DIM)
        np.testing.assert_array_equal(np.asarray(matrix[0]), vecs[2])
        np.testing.assert_array_equal(np.asarray(matrix[2]), vecs[9])
        assert await vector_store.count() == 3

    asyncio.run(_run())


def test_vector_store_empty_search(vector_store):
    """空库检索返回空列表。"""

    async def _run():
        results = await vector_store.search([0.0] * DIM, top_k=5)
        assert results == []

    asyncio.run(_run())


# ── KnowledgeStore ────────────────────────────────────────


def test_knowledge_store_document_lifecycle(tmp_path):
    """文档 upsert → 加载 → remove_document 物理删除。"""
    store = KnowledgeStore(tmp_path)

    async def _run():
        doc = KnowledgeDocument(title="测试文档", collection="default")
        await store.upsert_document(doc)
        docs = await store.load_documents("default")
        assert len(docs) == 1
        assert docs[0].doc_id == doc.doc_id

        # upsert 同 doc_id 覆盖更新
        doc.status = "ready"
        await store.upsert_document(doc)
        docs = await store.load_documents("default")
        assert len(docs) == 1 and docs[0].status == "ready"

        # 物理删除
        assert await store.remove_document("default", doc.doc_id) is True
        assert await store.load_documents("default", include_inactive=True) == []
        assert await store.remove_document("default", doc.doc_id) is False

    asyncio.run(_run())


def test_knowledge_store_chunks_and_raw(tmp_path):
    """分块追加/加载 + raw 全文读写 + 删除置 inactive。"""
    store = KnowledgeStore(tmp_path)

    async def _run():
        chunks = [
            KnowledgeChunk(chunk_id="doc_a#0000", doc_id="doc_a", collection="default",
                           ordinal=0, text="第一段内容", vector_row=0),
            KnowledgeChunk(chunk_id="doc_a#0001", doc_id="doc_a", collection="default",
                           ordinal=1, text="第二段内容", vector_row=1),
        ]
        await store.append_chunks(chunks)
        loaded = await store.load_chunks("default")
        assert len(loaded) == 2
        assert loaded[0].vector_row == 0

        # raw 全文
        await store.write_raw("default", "doc_a", "完整原文内容")
        raw = await store.read_raw("default", "doc_a")
        assert raw == "完整原文内容"

        # 删除文档 → chunks 置 inactive
        await store.mark_doc_chunks_inactive("default", "doc_a")
        loaded = await store.load_chunks("default")
        assert len(loaded) == 0

    asyncio.run(_run())


def test_knowledge_store_hash_dedup(tmp_path):
    """content_hash 去重查找。"""
    store = KnowledgeStore(tmp_path)

    async def _run():
        doc = KnowledgeDocument(title="dup", collection="default", content_hash="abc123")
        await store.upsert_document(doc)
        found = await store.find_document_by_hash("default", "abc123")
        assert found is not None
        assert found.doc_id == doc.doc_id
        assert await store.find_document_by_hash("default", "nonexistent") is None

    asyncio.run(_run())


def test_knowledge_store_stats(tmp_path):
    store = KnowledgeStore(tmp_path)

    async def _run():
        await store.upsert_document(
            KnowledgeDocument(title="d1", collection="default", status="ready"),
        )
        await store.upsert_document(
            KnowledgeDocument(title="d2", collection="default", status="failed"),
        )
        stats = await store.get_stats("default")
        assert stats["doc_count"] == 2
        assert stats["status_summary"]["ready"] == 1
        assert stats["status_summary"]["failed"] == 1

    asyncio.run(_run())
