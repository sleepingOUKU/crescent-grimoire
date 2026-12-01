"""KnowledgeManager — 知识库唯一对外门面。

串联 loaders → chunker → embedder → VectorStore/KnowledgeStore，
实现 ingest / delete / rebuild / stats。

原子性约束:
  - 先 embed 全部成功，再写 vectors.f32，最后写 chunks.jsonl（写入顺序约束）
  - 任一步失败 → 文档置 failed，不产生悬挂 chunk
  - 去重键 content_hash = sha256(归一化正文)

设计文档: docs/设计文档/知识库与RAG.md §4.4
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from crescent.capability.knowledge.chunker import chunk_document
from crescent.capability.knowledge.embedder import embed_texts
from crescent.capability.knowledge.loaders import LoadError, load_file, load_url, normalize_text
from crescent.models.knowledge import (
    CollectionMeta,
    KnowledgeChunk,
    KnowledgeDocument,
    RouteDecision,
)
from crescent.storage.knowledge_store import KnowledgeStore
from crescent.storage.vector_store import VectorStore

logger = logging.getLogger(__name__)

_MAX_NAME_LEN = 64
_RAW_PREVIEW_LIMIT = 200_000  # 详情接口 raw 预览截断上限（字符）
_LIST_PREVIEW_LIMIT = 60  # 文档列表内容预览上限（字符，前端按需再截断）


class KnowledgeDisabledError(Exception):
    """knowledge.enabled = false 时拒绝操作。"""


class IngestError(Exception):
    """摄入失败（带用户可读原因）。"""


class CollectionExistsError(IngestError):
    """创建 collection 时重名。"""


class CollectionNotFoundError(IngestError):
    """操作的 collection 不存在。"""


class KnowledgeManager:
    """知识库门面 — ingest / delete / rebuild / 查询 / collection 生命周期。"""

    def __init__(
        self,
        engine,
        config_manager,
        base_dir: str | Path | None = None,
        store: KnowledgeStore | None = None,
    ) -> None:
        self._engine = engine
        self._config = config_manager
        # 未显式传入时不在此解析路径：交给 KnowledgeStore 走数据根目录默认值
        # 支持外部注入单实例 store（与 retriever/router 共享，避免缓存错配）
        self._store = store or KnowledgeStore(base_dir)
        self._retriever = None  # P3 注入，写入后 invalidate 其缓存
        self._router = None  # P3 注入，search_routed 用

    # ── 配置 / 组件 ────────────────────────────────────────

    def _cfg(self) -> dict:
        return self._config.get_knowledge_config()

    def _check_enabled(self) -> dict:
        cfg = self._cfg()
        if not cfg.get("enabled", True):
            raise KnowledgeDisabledError("知识库功能已在配置中禁用 (knowledge.enabled=false)")
        return cfg

    @staticmethod
    def _validate_name(name: str) -> None:
        """校验 collection 名：路径穿越 + 长度 + '.' 开头。"""
        if not name or "/" in name or "\\" in name or name.startswith("."):
            raise ValueError(f"非法 collection 名称: {name!r}")
        if len(name) > _MAX_NAME_LEN:
            raise ValueError(f"collection 名称过长（最多 {_MAX_NAME_LEN} 字符）: {name!r}")

    def _resolve_collection(
        self,
        cfg: dict,
        collection: str | None,
        *,
        must_exist: bool = True,
    ) -> str:
        """解析 collection：空 → 报错（附可用列表）；must_exist 时校验存在性。"""
        name = (collection or "").strip()
        available = ", ".join(self._store.list_collections())
        if not name:
            raise IngestError(
                f"未指定知识库（collection）。可用知识库: {available or '(暂无，请先创建)'}"
            )
        try:
            self._validate_name(name)
        except ValueError as e:
            raise IngestError(str(e)) from e
        if must_exist and not self._store.collection_exists(name):
            raise CollectionNotFoundError(
                f"知识库不存在: {name}。可用知识库: {available or '(暂无，请先创建)'}"
            )
        return name

    def _vector_store(self, collection: str, cfg: dict) -> VectorStore:
        dim = cfg.get("embed", {}).get("dim", 1024)
        model = self._config.get("providers.embedding.model", "") or ""
        return VectorStore(self._store.collection_dir(collection), dim=dim, model=model)

    def _embed_kwargs(self, cfg: dict) -> dict:
        ec = cfg.get("embed", {})
        return {
            "batch_size": ec.get("batch_size", 16),
            "max_concurrency": ec.get("max_concurrency", 2),
            "max_retries": ec.get("max_retries", 3),
            "normalize": ec.get("normalize", True),
        }

    def attach_retriever(self, retriever) -> None:
        """注入检索器（P3），写入操作后失效其缓存。"""
        self._retriever = retriever

    def attach_router(self, router) -> None:
        """注入路由器（P3），search_routed 缺省自动选库。"""
        self._router = router

    async def search(
        self,
        query: str,
        collection: str | None = None,
        top_n: int | None = None,
    ) -> list:
        """门面透传：明确指定库的混合检索（Web 层沿用，保持 list 返回）。"""
        self._check_enabled()
        if self._retriever is None:
            raise IngestError("检索器未接入，请确认知识库已正确初始化")
        return await self._retriever.search(query, collection=collection, top_n=top_n)

    async def search_routed(
        self,
        query: str,
        collection: str | None = None,
        top_n: int | None = None,
    ) -> tuple[list, RouteDecision]:
        """带路由的检索：collection 缺省时由 Router 自动选库（agent_loop 保持纯净）。

        Returns:
            (results, RouteDecision)
        """
        self._check_enabled()
        if self._retriever is None:
            raise IngestError("检索器未接入，请确认知识库已正确初始化")

        # 显式指定库：尊重调用方意图，校验后直查
        if collection:
            name = collection.strip()
            try:
                self._validate_name(name)
            except ValueError:
                return [], RouteDecision(
                    collections=[],
                    method="empty",
                    reason=f"非法知识库名称: {name}",
                )
            if not self._store.collection_exists(name):
                return [], RouteDecision(
                    collections=[],
                    method="empty",
                    reason=f"知识库不存在: {name}",
                )
            results = await self._retriever.search(query, collections=[name], top_n=top_n)
            return results, RouteDecision(
                collections=[name],
                method="single",
                reason="显式指定知识库",
            )

        # 缺省 → 路由选库（未接 router 时退化全库 fanout）
        if self._router is not None:
            decision = await self._router.route(query)
        else:
            decision = RouteDecision(
                collections=self._store.list_collections(),
                method="fanout",
                reason="路由器未接入，全库检索",
            )
        if not decision.collections:
            return [], decision
        results = await self._retriever.search(
            query,
            collections=decision.collections,
            top_n=top_n,
        )
        return results, decision

    def _invalidate_retriever(self) -> None:
        if self._retriever is not None:
            invalidate = getattr(self._retriever, "invalidate", None)
            if callable(invalidate):
                invalidate()

    # ── 摄入 ───────────────────────────────────────────────

    async def ingest_file(
        self,
        path: str | Path,
        collection: str | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        """摄入本地文件。Returns: ingest 结果 dict。"""
        cfg = self._check_enabled()
        fp = Path(path)
        if not fp.is_file():
            raise IngestError(f"文件不存在: {fp}")

        ic = cfg.get("ingest", {})
        max_mb = ic.get("max_file_mb", 20)
        size = fp.stat().st_size
        if size > max_mb * 1024 * 1024:
            raise IngestError(f"文件超过大小限制 ({max_mb}MB): {fp.name}")
        allowed = {e.lower() for e in ic.get("allowed_ext", [])}
        if allowed and fp.suffix.lower() not in allowed:
            raise IngestError(f"文件格式不在允许列表: {fp.suffix}")

        try:
            title, text = load_file(fp)
        except LoadError as e:
            raise IngestError(str(e)) from e

        return await self._ingest_core(
            cfg,
            title=title,
            text=text,
            source_type="file",
            source_uri=str(fp.resolve()),
            size_bytes=size,
            tags=tags or [],
            collection=collection,
        )

    async def ingest_upload(
        self,
        data: bytes,
        filename: str,
        collection: str | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        """摄入上传文件：持久化到知识库 uploads 目录，source_uri 指向持久路径。

        修复 bug 3.6：此前把临时文件路径写入 source_uri，路由 finally 删除后来源失效。
        """
        cfg = self._check_enabled()
        if not data:
            raise IngestError("上传文件为空")
        ic = cfg.get("ingest", {})
        max_mb = ic.get("max_file_mb", 20)
        if len(data) > max_mb * 1024 * 1024:
            raise IngestError(f"文件超过大小限制 ({max_mb}MB)")
        suffix = Path(filename or "file").suffix or ".txt"
        allowed = {e.lower() for e in ic.get("allowed_ext", [])}
        if allowed and suffix.lower() not in allowed:
            raise IngestError(f"文件格式不在允许列表: {suffix}")

        uploads_dir = self._store._base / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        target = uploads_dir / f"{int(time.time() * 1000)}{suffix}"
        await asyncio.to_thread(target.write_bytes, data)
        return await self.ingest_file(target, collection=collection, tags=tags)

    async def ingest_url(
        self,
        url: str,
        collection: str | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        """摄入网页 URL。Returns: ingest 结果 dict。"""
        cfg = self._check_enabled()
        if not url.startswith(("http://", "https://")):
            raise IngestError(f"非法 URL: {url}")
        try:
            title, text = await load_url(url)
        except LoadError as e:
            raise IngestError(str(e)) from e
        except Exception as e:  # noqa: BLE001 — httpx 网络异常统一包装
            raise IngestError(f"抓取 URL 失败: {url} ({e})") from e

        return await self._ingest_core(
            cfg,
            title=title,
            text=text,
            source_type="url",
            source_uri=url,
            size_bytes=len(text.encode("utf-8")),
            tags=tags or [],
            collection=collection,
        )

    async def ingest_text(
        self,
        title: str,
        text: str,
        collection: str | None = None,
        source_uri: str = "",
        tags: list[str] | None = None,
    ) -> dict:
        """直接摄入文本内容。Returns: ingest 结果 dict。"""
        cfg = self._check_enabled()
        return await self._ingest_core(
            cfg,
            title=title or "未命名文档",
            text=text,
            source_type="text",
            source_uri=source_uri,
            size_bytes=len(text.encode("utf-8")),
            tags=tags or [],
            collection=collection,
        )

    async def _ingest_core(
        self,
        cfg: dict,
        *,
        title: str,
        text: str,
        source_type: str,
        source_uri: str,
        size_bytes: int,
        tags: list[str],
        collection: str | None,
    ) -> dict:
        """摄入核心流程（原子性 + 去重 + 写入顺序约束）。"""
        collection = self._resolve_collection(cfg, collection)
        text = normalize_text(text)
        if not text.strip():
            raise IngestError("文档内容为空，无法摄入")

        # 1. 去重
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        duplicate = await self._find_duplicate(collection, content_hash, title)
        if duplicate is not None:
            return duplicate

        # 2. 登记文档（status=embedding）+ 保存原文
        doc = KnowledgeDocument(
            collection=collection,
            title=title,
            source_type=source_type,
            source_uri=source_uri,
            content_hash=content_hash,
            size_bytes=size_bytes,
            status="embedding",
            tags=tags,
        )
        await self._store.upsert_document(doc)
        await self._store.write_raw(collection, doc.doc_id, text)

        try:
            chunk_count = await self._embed_and_index(
                cfg,
                doc,
                title=title,
                text=text,
                source_uri=source_uri,
                tags=tags,
                collection=collection,
            )
        except Exception as e:
            await self._mark_document_failed(doc, title, e)
            if isinstance(e, IngestError):
                raise
            raise IngestError(f"摄入失败: {e}") from e

        logger.info(
            "[Knowledge] 摄入完成: %s → %s (%d chunks, collection=%s)",
            title,
            doc.doc_id,
            chunk_count,
            collection,
        )
        return {
            "duplicate": False,
            "doc_id": doc.doc_id,
            "collection": collection,
            "chunk_count": chunk_count,
            "title": title,
        }

    async def _find_duplicate(
        self, collection: str, content_hash: str, title: str
    ) -> dict[str, Any] | None:
        """去重：命中同 collection 下相同 content_hash 的文档时返回其摘要。"""
        existing = await self._store.find_document_by_hash(collection, content_hash)
        if existing is None:
            return None
        logger.debug("[Knowledge] 内容重复，跳过摄入: %s → %s", title, existing.doc_id)
        return {
            "duplicate": True,
            "doc_id": existing.doc_id,
            "collection": collection,
            "chunk_count": existing.chunk_count,
        }

    async def _embed_and_index(
        self,
        cfg: dict[str, Any],
        doc: KnowledgeDocument,
        *,
        title: str,
        text: str,
        source_uri: str,
        tags: list[str],
        collection: str,
    ) -> int:
        """分块 → 向量化 → 按序落盘 → 文档置 ready，返回 chunk 数量。"""
        # 3. 分块
        cc = cfg.get("chunk", {})
        raw_chunks = chunk_document(
            text,
            target_chars=cc.get("target_chars", 1000),
            overlap_chars=cc.get("overlap_chars", 150),
            min_chars=cc.get("min_chars", 120),
            max_chars=cc.get("max_chars", 2000),
        )
        if not raw_chunks:
            raise IngestError("分块结果为空（文档可能全为空白/格式异常）")

        # 4. 批量向量化（全部成功才落盘，保证原子性）
        vectors = await embed_texts(
            self._engine,
            [rc.text for rc in raw_chunks],
            **self._embed_kwargs(cfg),
        )

        # 5. 先写向量 → 再写 chunks（写入顺序约束）
        vstore = self._vector_store(collection, cfg)
        meta = await vstore.load_meta()
        if meta.get("model") and meta["model"] != vstore.model:
            raise IngestError(
                f"embedding 模型已变更 ({meta['model']} → {vstore.model})，"
                f"请先重建集合索引 (rebuild)"
            )
        start_row, n = await vstore.append(vectors)
        if n != len(raw_chunks):
            raise IngestError(f"向量写入数量异常: 期望 {len(raw_chunks)}, 实际 {n}")

        chunks = [
            KnowledgeChunk(
                chunk_id=f"{doc.doc_id}#{idx:04d}",
                doc_id=doc.doc_id,
                collection=collection,
                ordinal=idx,
                text=rc.text,
                heading_path=rc.heading_path,
                char_start=rc.char_start,
                char_end=rc.char_end,
                token_estimate=rc.token_estimate,
                title=title,
                source_uri=source_uri,
                tags=tags,
                vector_row=start_row + idx,
            )
            for idx, rc in enumerate(raw_chunks)
        ]
        await self._store.append_chunks(chunks)

        # 6. 文档置 ready
        doc.status = "ready"
        doc.chunk_count = len(chunks)
        doc.embed_model = vstore.model
        doc.embed_dim = len(vectors[0])
        await self._store.upsert_document(doc)
        self._invalidate_retriever()
        return len(chunks)

    async def _mark_document_failed(
        self, doc: KnowledgeDocument, title: str, e: Exception
    ) -> None:
        """失败回滚语义：置 failed（upsert 覆盖 embedding 态记录）。"""
        doc.status = "failed"
        doc.error = str(e)[:500]
        try:
            await self._store.upsert_document(doc)
        except Exception:  # noqa: BLE001
            logger.exception("[Knowledge] 写入 failed 状态失败: %s", doc.doc_id)
        logger.error("[Knowledge] 摄入失败 %s: %s", title, e)

    # ── 删除 ───────────────────────────────────────────────

    async def delete_document(
        self,
        doc_id: str,
        collection: str | None = None,
        compact: bool = False,
    ) -> dict:
        """删除文档（物理移除元数据 + chunks 置 inactive + 清理 raw）。

        Args:
            compact: 是否立即压缩向量文件（默认 False，惰性清理理由删）。
        """
        cfg = self._check_enabled()
        collection = self._resolve_collection(cfg, collection)

        removed = await self._store.remove_document(collection, doc_id)
        if not removed:
            raise IngestError(f"文档不存在: {doc_id}")
        await self._store.mark_doc_chunks_inactive(collection, doc_id)
        await self._store.delete_raw(collection, doc_id)
        await self._store.refresh_global_index()

        if compact:
            await self._compact_vectors(collection)

        self._invalidate_retriever()
        logger.info("[Knowledge] 已删除文档: %s (collection=%s)", doc_id, collection)
        return {"doc_id": doc_id, "collection": collection, "deleted": True}

    # ── 重建 / 压缩 ────────────────────────────────────────

    async def rebuild(self, collection: str | None = None) -> dict:
        """全量重建集合：raw 原文 → 重新分块 → 重新向量化。

        用于 embedding 模型变更后的全量刷新。
        """
        cfg = self._check_enabled()
        collection = self._resolve_collection(cfg, collection)
        docs = await self._store.load_documents(collection)
        if not docs:
            return {"collection": collection, "rebuilt": 0, "failed": 0}

        rebuilt, failed = 0, 0
        for doc in docs:
            raw = await self._store.read_raw(collection, doc.doc_id)
            if raw is None:
                logger.warning("[Knowledge] rebuild 跳过（raw 缺失）: %s", doc.doc_id)
                failed += 1
                continue
            # 置 inactive + compact 清掉旧向量，再以同内容重新摄入
            doc.active = False
            await self._store.upsert_document(doc)
            await self._store.mark_doc_chunks_inactive(collection, doc.doc_id)
        await self._compact_vectors(collection)

        for doc in docs:
            raw = await self._store.read_raw(collection, doc.doc_id)
            if raw is None:
                continue
            try:
                # 直接走核心流程（hash 不变，需临时绕过 hash 去重 → 先删 hash 行已由 inactive 处理）
                await self._ingest_core(
                    cfg,
                    title=doc.title,
                    text=raw,
                    source_type=doc.source_type,
                    source_uri=doc.source_uri,
                    size_bytes=doc.size_bytes,
                    tags=doc.tags,
                    collection=collection,
                )
                rebuilt += 1
            except IngestError as e:
                logger.error("[Knowledge] rebuild 单文档失败 %s: %s", doc.doc_id, e)
                failed += 1

        self._invalidate_retriever()
        logger.info(
            "[Knowledge] rebuild 完成: collection=%s 成功 %d 失败 %d",
            collection,
            rebuilt,
            failed,
        )
        return {"collection": collection, "rebuilt": rebuilt, "failed": failed}

    async def _compact_vectors(self, collection: str) -> None:
        """按 active chunks 压缩 vectors.f32 并重排 vector_row。"""
        cfg = self._cfg()
        vstore = self._vector_store(collection, cfg)
        chunks = await self._store.load_chunks(collection, include_inactive=True)
        active = [c for c in chunks if c.active and c.vector_row >= 0]
        keep_rows = [c.vector_row for c in active]
        mapping = await vstore.compact(keep_rows)
        for c in chunks:
            if c.active:
                c.vector_row = mapping.get(c.vector_row, -1)
        await self._store.rewrite_chunks(collection, chunks)
        logger.info("[Knowledge] 向量压缩完成: collection=%s 保留 %d 行", collection, len(active))

    # ── 查询 ───────────────────────────────────────────────

    async def list_documents(
        self,
        collection: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> dict:
        """文档列表（created_at 倒序；page/page_size 缺省时返回全量）。

        分页分支附加 preview 字段（raw 开头归一化文本，供前端展示内容预览）。
        """
        cfg = self._check_enabled()
        collection = self._resolve_collection(cfg, collection)
        docs = await self._store.load_documents(collection)
        docs.sort(key=lambda d: d.created_at or "", reverse=True)
        total = len(docs)
        if page is None:
            return {
                "items": [asdict(d) for d in docs],
                "total": total,
                "page": 1,
                "page_size": max(total, 1),
            }
        page = max(1, page)
        page_size = min(max(1, page_size or 20), 100)
        start = (page - 1) * page_size
        page_docs = docs[start : start + page_size]
        # 只读当前页文档的 raw 开头，并发取预览
        heads = await asyncio.gather(
            *(
                self._store.read_raw_head(collection, d.doc_id, _LIST_PREVIEW_LIMIT * 2)
                for d in page_docs
            )
        )
        items = []
        for d, head in zip(page_docs, heads):
            item = asdict(d)
            item["preview"] = " ".join((head or "").split())[:_LIST_PREVIEW_LIMIT]
            items.append(item)
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    async def get_document(
        self,
        doc_id: str,
        collection: str | None = None,
        with_raw: bool = True,
    ) -> dict:
        """单文档详情（含 raw 全文预览，超长截断）。"""
        cfg = self._check_enabled()
        collection = self._resolve_collection(cfg, collection)
        target = next(
            (d for d in await self._store.load_documents(collection) if d.doc_id == doc_id),
            None,
        )
        if target is None:
            raise IngestError(f"文档不存在: {doc_id}")
        data = asdict(target)
        if with_raw:
            raw = await self._store.read_raw(collection, doc_id) or ""
            data["raw"] = raw[:_RAW_PREVIEW_LIMIT]
            data["raw_truncated"] = len(raw) > _RAW_PREVIEW_LIMIT
        return data

    async def get_stats(self, collection: str | None = None) -> dict:
        cfg = self._check_enabled()
        collection = self._resolve_collection(cfg, collection)
        stats = await self._store.get_stats(collection)
        vstore = self._vector_store(collection, cfg)
        stats["vector_count"] = await vstore.count()
        stats["embed_model"] = vstore.model
        return stats

    def list_collections(self) -> list[dict]:
        """列出全部 collection（含元数据：name/description/keywords/created_at）。"""
        return [asdict(m) for m in self._store.list_collection_metas()]

    # ── collection 生命周期 ──────────────────────────────

    async def create_collection(
        self,
        name: str,
        description: str = "",
        keywords: list[str] | None = None,
    ) -> dict:
        """创建知识库（目录 + meta.json）。重名报错 CollectionExistsError。"""
        self._check_enabled()
        name = (name or "").strip()
        try:
            self._validate_name(name)
        except ValueError as e:
            raise IngestError(str(e)) from e
        if self._store.collection_exists(name):
            raise CollectionExistsError(f"知识库已存在: {name}")

        now = datetime.now().isoformat()
        meta = CollectionMeta(
            name=name,
            description=(description or "").strip(),
            keywords=[k.strip() for k in (keywords or []) if k and k.strip()],
            created_at=now,
            updated_at=now,
        )
        self._store.create_collection_dir(name)
        self._store.write_collection_meta(meta)
        await self._store.refresh_global_index()
        self._invalidate_retriever()
        logger.info("[Knowledge] 已创建知识库: %s", name)
        return asdict(meta)

    async def update_collection(
        self,
        name: str,
        description: str | None = None,
        keywords: list[str] | None = None,
    ) -> dict:
        """更新知识库描述/关键词。"""
        self._check_enabled()
        name = (name or "").strip()
        try:
            self._validate_name(name)
        except ValueError as e:
            raise IngestError(str(e)) from e
        meta = self._store.get_collection_meta(name)
        if meta is None:
            raise CollectionNotFoundError(f"知识库不存在: {name}")

        if description is not None:
            meta.description = description.strip()
        if keywords is not None:
            meta.keywords = [k.strip() for k in keywords if k and k.strip()]
        meta.updated_at = datetime.now().isoformat()
        self._store.write_collection_meta(meta)
        logger.info("[Knowledge] 已更新知识库元数据: %s", name)
        return asdict(meta)

    async def delete_collection(self, name: str) -> dict:
        """删除知识库（rmtree 目录 + 刷新 index，不可恢复）。"""
        self._check_enabled()
        name = (name or "").strip()
        try:
            self._validate_name(name)
        except ValueError as e:
            raise IngestError(str(e)) from e
        if not self._store.collection_exists(name):
            raise CollectionNotFoundError(f"知识库不存在: {name}")

        await self._store.remove_collection_dir(name)
        await self._store.refresh_global_index()
        self._invalidate_retriever()
        logger.info("[Knowledge] 已删除知识库: %s", name)
        return {"name": name, "deleted": True}
