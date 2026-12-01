"""KnowledgeRetriever — BM25 + Dense + RRF 融合 + rerank（支持跨库）。

检索流水线:
  1. BM25 (jieba 分词，内存索引随 per-collection version 失效)
  2. Dense (VectorStore 归一化点积，query embedding 跨库只算一次)
  3. 多库并行 → 全局候选池 + 全局 RRF 融合 (k=60) 取 candidate_k 候选
  4. rerank (若已配置 reranker) — 失败自动降级 RRF 分数
  5. min_score 过滤 + 模型指纹校验（embed 模型变更时拒绝 dense）

设计文档: docs/设计文档/知识库与RAG.md §5.1
"""

from __future__ import annotations

import asyncio
import logging
import math

from crescent.capability.knowledge.embedder import embed_query
from crescent.capability.knowledge.tokenize import tokenize
from crescent.models.knowledge import KnowledgeChunk, RetrievedChunk
from crescent.storage.knowledge_store import KnowledgeStore
from crescent.storage.vector_store import VectorStore

logger = logging.getLogger(__name__)

_RRF_K = 60
_BM25_K1 = 1.5
_BM25_B = 0.75


class _BM25Index:
    """轻量内存 BM25 索引（chunk 规模 < 1 万，暴力足够）。"""

    def __init__(self, chunks: list[KnowledgeChunk]) -> None:
        self.chunks = chunks
        self.doc_tokens: list[list[str]] = [tokenize(c.text) for c in chunks]
        self.doc_lens = [len(t) for t in self.doc_tokens]
        self.avgdl = sum(self.doc_lens) / len(chunks) if chunks else 1.0
        n = len(chunks)
        df: dict[str, int] = {}
        for tokens in self.doc_tokens:
            for term in set(tokens):
                df[term] = df.get(term, 0) + 1
        self.idf = {term: math.log((n - cnt + 0.5) / (cnt + 0.5) + 1.0) for term, cnt in df.items()}

    def score(self, query_tokens: list[str], top_k: int) -> list[tuple[int, float]]:
        """Returns: [(chunk 下标, 分数)] 降序。"""
        scores: list[float] = [0.0] * len(self.chunks)
        for term in query_tokens:
            idf = self.idf.get(term)
            if idf is None:
                continue
            for i, tokens in enumerate(self.doc_tokens):
                tf = tokens.count(term)
                if tf == 0:
                    continue
                denom = tf + _BM25_K1 * (1 - _BM25_B + _BM25_B * self.doc_lens[i] / self.avgdl)
                scores[i] += idf * tf * (_BM25_K1 + 1) / denom
        ranked = sorted(
            ((i, s) for i, s in enumerate(scores) if s > 0),
            key=lambda x: -x[1],
        )
        return ranked[:top_k]


class KnowledgeRetriever:
    """混合检索器（BM25 + dense + RRF + rerank）。"""

    def __init__(self, engine, config_manager, store: KnowledgeStore) -> None:
        self._engine = engine
        self._config = config_manager
        self._store = store
        # collection → (version, _BM25Index)
        self._index_cache: dict[str, tuple[int, _BM25Index]] = {}

    # ── 缓存 ───────────────────────────────────────────────

    def invalidate(self) -> None:
        """摄入/删除后由 KnowledgeManager 调用。"""
        self._index_cache.clear()

    async def _get_bm25(self, collection: str) -> _BM25Index:
        version = self._store.version_of(collection)
        cached = self._index_cache.get(collection)
        if cached is not None and cached[0] == version:
            return cached[1]
        chunks = await self._store.load_chunks(collection)
        index = _BM25Index(chunks)
        self._index_cache[collection] = (version, index)
        logger.debug("[Retriever] BM25 索引重建: collection=%s chunks=%d", collection, len(chunks))
        return index

    def _retrieve_cfg(self) -> dict:
        cfg = self._config.get_knowledge_config().get("retrieve", {})
        return {
            "dense_k": cfg.get("dense_k", 40),
            "bm25_k": cfg.get("bm25_k", 40),
            "candidate_k": cfg.get("candidate_k", 30),
            "rerank_top_n": cfg.get("rerank_top_n", 6),
            "min_score": cfg.get("min_score", 0.2),
            "rerank_char_limit": cfg.get("rerank_char_limit", 1200),
            "hybrid": cfg.get("hybrid", True),
        }

    def _current_embed_model(self) -> str:
        return self._config.get("providers.embedding.model", "") or ""

    # ── 检索主流程 ─────────────────────────────────────────

    async def search(
        self,
        query: str,
        collection: str | None = None,
        top_n: int | None = None,
        *,
        collections: list[str] | None = None,
    ) -> list[RetrievedChunk]:
        """混合检索（支持跨库：collections 优先于 collection）。Returns: 按相关性降序。"""
        query = query.strip()
        if not query:
            return []
        # targets 解析：未指定任何库 → 空结果（不再伪造 default）
        targets = list(collections) if collections else ([collection] if collection else [])
        targets = [t for t in targets if t]
        if not targets:
            return []
        kcfg = self._config.get_knowledge_config()
        rcfg = self._retrieve_cfg()
        top_n = top_n or rcfg["rerank_top_n"]

        # 1. 各库 dense 可用性（模型指纹校验）
        dense_flags = await asyncio.gather(*(self._dense_available(c) for c in targets))

        # 2. query embedding 只算一次（先 gather 可用性再 embed）
        qvec: list[float] | None = None
        if rcfg["hybrid"] and any(dense_flags):
            try:
                qvec = await embed_query(
                    self._engine,
                    query,
                    normalize=kcfg.get("embed", {}).get("normalize", True),
                )
            except Exception as e:  # noqa: BLE001 — embed 失败降级纯 BM25
                logger.warning("[Retriever] query embedding 失败，降级 BM25: %s", e)

        # 3. 多库并行检索（单库异常跳过，不影响其余库）
        per_col = await asyncio.gather(
            *(
                self._search_one(
                    query,
                    c,
                    qvec if (rcfg["hybrid"] and ok) else None,
                    rcfg,
                    kcfg,
                )
                for c, ok in zip(targets, dense_flags)
            ),
            return_exceptions=True,
        )

        # 4. 全局候选池：各库 chunks 拼接为扁平池，库内下标重映射为全局下标
        pool_chunks: list[KnowledgeChunk] = []
        rank_lists: list[list[tuple[int, float]]] = []
        for c, r in zip(targets, per_col):
            if isinstance(r, BaseException):
                logger.warning("[Retriever] 库 %s 检索异常，跳过: %s", c, r)
                continue
            chunks, bm25_hits, dense_hits = r
            if not chunks:
                continue
            offset = len(pool_chunks)
            pool_chunks.extend(chunks)
            if bm25_hits:
                rank_lists.append([(i + offset, s) for i, s in bm25_hits])
            if dense_hits:
                rank_lists.append([(i + offset, s) for i, s in dense_hits])

        if not rank_lists:
            return []

        # 5. 全局 RRF 融合
        candidates = self._rrf(rank_lists, rcfg["candidate_k"])

        # 6. rerank（可用则用，失败降级 RRF 分数）
        final, method = await self._maybe_rerank(query, pool_chunks, candidates, rcfg)

        # 7. min_score 过滤 + 组装结果
        results: list[RetrievedChunk] = []
        for idx, score in final:
            if score < rcfg["min_score"] and method == "rerank":
                continue
            c = pool_chunks[idx]
            results.append(
                RetrievedChunk(
                    chunk_id=c.chunk_id,
                    doc_id=c.doc_id,
                    collection=c.collection,
                    title=c.title,
                    heading_path=c.heading_path,
                    source_uri=c.source_uri,
                    text=c.text,
                    relevance_score=round(float(score), 4),
                    retrieval_method=method,
                )
            )
        return results[:top_n]

    # ── 子步骤 ─────────────────────────────────────

    async def _search_one(
        self,
        query: str,
        collection: str,
        qvec: list[float] | None,
        rcfg: dict,
        kcfg: dict,
    ) -> tuple[list[KnowledgeChunk], list[tuple[int, float]], list[tuple[int, float]]]:
        """单库检索。Returns: (chunks, bm25_hits, dense_hits)，下标均相对 chunks。"""
        bm25_index = await self._get_bm25(collection)
        chunks = bm25_index.chunks
        if not chunks:
            return chunks, [], []

        bm25_hits = bm25_index.score(tokenize(query), rcfg["bm25_k"])

        dense_hits: list[tuple[int, float]] = []
        if qvec is not None:
            try:
                dense_hits = await self._dense_search(collection, qvec, rcfg["dense_k"], kcfg)
            except Exception as e:  # noqa: BLE001 — dense 失败降级纯 BM25
                logger.warning("[Retriever] dense 检索失败(%s)，降级 BM25: %s", collection, e)
        return chunks, bm25_hits, dense_hits

    async def _dense_available(self, collection: str) -> bool:
        """检查向量库模型指纹与当前 embedding 模型一致。"""
        from crescent.core.llm_engine import PURPOSE_EMBEDDING

        if not self._engine.has_purpose(PURPOSE_EMBEDDING):
            return False
        meta_path = self._store.collection_dir(collection) / "vectors.meta.json"
        if not meta_path.is_file():
            return False
        vstore = VectorStore(self._store.collection_dir(collection), dim=1, model="")
        meta = await vstore.load_meta()
        if not meta.get("model"):
            return True
        return meta["model"] == self._current_embed_model()

    async def _dense_search(
        self,
        collection: str,
        qvec: list[float],
        top_k: int,
        kcfg: dict,
    ) -> list[tuple[int, float]]:
        """Returns: [(chunk 下标, 余弦分)]。qvec 由调用方一次性 embed，row→下标 经 vector_row 映射。"""  # noqa: E501
        chunks = await self._store.load_chunks(collection)
        row_to_idx = {c.vector_row: i for i, c in enumerate(chunks) if c.vector_row >= 0}
        if not row_to_idx:
            return []

        ecfg = kcfg.get("embed", {})
        vstore = VectorStore(
            self._store.collection_dir(collection),
            dim=ecfg.get("dim", 1024),
            model=self._current_embed_model(),
        )
        hits = await vstore.search(qvec, top_k=top_k)
        return [(row_to_idx[row], score) for row, score in hits if row in row_to_idx]

    @staticmethod
    def _rrf(
        rank_lists: list[list[tuple[int, float]]],
        candidate_k: int,
    ) -> list[tuple[int, float]]:
        """全局 RRF 融合: score = Σ 1/(k + rank)，rank 从 1 开始。

        rank_lists 为各库的 bm25/dense 排名列表（下标已映射到全局候选池）。
        """
        scores: dict[int, float] = {}
        for hits in rank_lists:
            for rank, (idx, _) in enumerate(hits, start=1):
                scores[idx] = scores.get(idx, 0.0) + 1.0 / (_RRF_K + rank)
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        return ranked[:candidate_k]

    async def _maybe_rerank(
        self,
        query: str,
        chunks: list[KnowledgeChunk],
        candidates: list[tuple[int, float]],
        rcfg: dict,
    ) -> tuple[list[tuple[int, float]], str]:
        """若配置了 reranker 则重排，失败降级 RRF 分数。

        Returns:
            ([(chunk 下标, 分数)], "rerank" | "rrf" | "bm25" | "dense")
        """
        from crescent.core.llm_engine import PURPOSE_RERANK

        if not self._engine.has_purpose(PURPOSE_RERANK):
            method = "rrf"
            return candidates, method

        documents = [chunks[idx].text[: rcfg["rerank_char_limit"]] for idx, _ in candidates]
        try:
            ranked = await self._engine.rerank(
                query,
                documents,
                top_n=rcfg["rerank_top_n"],
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[Retriever] rerank 失败，降级 RRF: %s", e)
            return candidates, "rrf"

        idxs = [candidates[rank_idx][0] for rank_idx, _ in ranked]
        return list(zip(idxs, (score for _, score in ranked))), "rerank"
