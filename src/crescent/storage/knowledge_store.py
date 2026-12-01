"""KnowledgeStore — 知识库文档/分块元数据落盘。

自持 base_dir（data/knowledge/），不塞进 StorageManager（已 1200+ 行）。

磁盘布局:
    data/knowledge/
      index.json                  # {collections:[{name,doc_count,chunk_count,...}]}
      {collection}/
        documents.json            # 文档元数据唯一真相（RMW 原子重写，无墓碑行）
        chunks.jsonl              # 不含向量（向量在 vectors.f32）
        raw/{doc_id}.txt          # 解析后全文，供 reindex / 邻块扩展

写入顺序约束（由 KnowledgeManager 保证）: 先 vectors 后 chunks，
否则 chunk.vector_row 会悬挂引用。

设计文档: docs/设计文档/知识库与RAG.md §4.2
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from crescent.models.knowledge import CollectionMeta, KnowledgeChunk, KnowledgeDocument
from crescent.utils.file_lock import lock_file, unlock_file

logger = logging.getLogger(__name__)


class KnowledgeStore:
    """知识库元数据存储（documents + chunks + raw + index）。"""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        """base_dir 缺省时落在数据根目录下的 ``knowledge/``（跟随 CRESCENT_DATA_DIR）。"""
        from crescent.core.paths import resolve_dir

        self._base = resolve_dir(base_dir, "knowledge")
        # per-collection 缓存失效计数：单库写入不再使全部 BM25 缓存失效
        self._versions: dict[str, int] = {}
        self._meta_cache: dict[str, CollectionMeta] = {}
        # per-collection 协程锁：串行化 documents/chunks 的 read-modify-write，
        # 防止并发 upsert/remove 丢更新、rewrite_chunks 覆盖并发 append
        self._locks: dict[str, asyncio.Lock] = {}

    def _collection_lock(self, collection: str) -> asyncio.Lock:
        return self._locks.setdefault(collection, asyncio.Lock())

    @property
    def version(self) -> int:
        """全局版本（各库版本之和，仅供兼容/调试观察）。"""
        return sum(self._versions.values())

    def version_of(self, collection: str) -> int:
        """指定 collection 的缓存失效计数。"""
        return self._versions.get(collection, 0)

    def _bump(self, collection: str) -> None:
        self._versions[collection] = self._versions.get(collection, 0) + 1

    # ── 路径 ───────────────────────────────────────────────

    def collection_dir(self, collection: str) -> Path:
        return self._base / collection

    def _documents_path(self, collection: str) -> Path:
        return self.collection_dir(collection) / "documents.json"

    def _chunks_jsonl(self, collection: str) -> Path:
        return self.collection_dir(collection) / "chunks.jsonl"

    def _raw_path(self, collection: str, doc_id: str) -> Path:
        return self.collection_dir(collection) / "raw" / f"{doc_id}.txt"

    def _index_path(self) -> Path:
        return self._base / "index.json"

    # ── JSONL 追加（跨平台文件锁） ──────────────────────────

    async def _append_jsonl(self, path: Path, records: list[dict], collection: str = "") -> None:
        if not records:
            return
        lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)

        # 协程锁与 rewrite_chunks 互斥，防止 rewrite 的 rename→重写窗口覆盖并发追加
        async with self._collection_lock(collection):

            def _append() -> None:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as f:
                    lock_file(f)
                    try:
                        f.write(lines)
                        f.flush()
                    finally:
                        unlock_file(f)

            await asyncio.to_thread(_append)
            self._bump(collection)

    async def _read_jsonl(self, path: Path) -> list[dict]:
        if not path.is_file():
            return []

        def _read() -> list[dict]:
            results: list[dict] = []
            with path.open("r", encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        results.append(json.loads(line))
                    except json.JSONDecodeError:
                        logger.warning("[KnowledgeStore] 损坏行跳过 %s:%d", path.name, lineno)
            return results

        return await asyncio.to_thread(_read)

    # ── 文档（documents.json 唯一真相，RMW 原子重写） ─────

    async def load_documents(
        self,
        collection: str,
        include_inactive: bool = False,
        strict: bool = False,
    ) -> list[KnowledgeDocument]:
        """加载文档列表（按落盘顺序；include_inactive 仅控制 active 过滤）。

        Args:
            strict: True 时 documents.json 损坏直接抛错，防止
                "损坏→读空→save 覆盖"的数据丢失链（upsert/remove 使用）。
        """
        path = self._documents_path(collection)

        def _read() -> list[dict]:
            if not path.is_file():
                return []
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                if strict:
                    raise RuntimeError(
                        f"[KnowledgeStore] documents.json 损坏，拒绝覆盖: {path}"
                    ) from exc
                logger.warning("[KnowledgeStore] documents.json 损坏: %s", path)
                return []
            return [e for e in data.get("entries", []) if isinstance(e, dict)]

        rows = await asyncio.to_thread(_read)
        docs = [_doc_from_dict(r) for r in rows]
        if not include_inactive:
            docs = [d for d in docs if d.active]
        return docs

    async def save_documents(self, collection: str, docs: list[KnowledgeDocument]) -> None:
        """全量重写 documents.json（原子：唯一 .tmp + replace）。"""
        from crescent.utils.id_generator import generate_id

        index = {
            "updated_at": datetime.now().isoformat(),
            "entries": [asdict(d) for d in docs],
        }
        path = self._documents_path(collection)
        tmp = path.parent / f"{path.stem}.{generate_id()}.tmp"

        def _write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)

        await asyncio.to_thread(_write)
        self._bump(collection)

    async def upsert_document(self, doc: KnowledgeDocument) -> None:
        """新增或按 doc_id 覆盖更新文档（per-collection 锁内 RMW）。"""
        async with self._collection_lock(doc.collection):
            docs = await self.load_documents(doc.collection, include_inactive=True, strict=True)
            for i, d in enumerate(docs):
                if d.doc_id == doc.doc_id:
                    docs[i] = doc
                    break
            else:
                docs.append(doc)
            await self.save_documents(doc.collection, docs)

    async def remove_document(self, collection: str, doc_id: str) -> bool:
        """物理移除文档记录。Returns: 是否存在并被移除。"""
        async with self._collection_lock(collection):
            docs = await self.load_documents(collection, include_inactive=True, strict=True)
            kept = [d for d in docs if d.doc_id != doc_id]
            if len(kept) == len(docs):
                return False
            await self.save_documents(collection, kept)
            return True

    async def find_document_by_hash(
        self,
        collection: str,
        content_hash: str,
    ) -> KnowledgeDocument | None:
        """按 content_hash 查找 active 文档（去重用）。"""
        for doc in await self.load_documents(collection):
            if doc.content_hash == content_hash:
                return doc
        return None

    # ── 分块 ───────────────────────────────────────────────

    async def append_chunks(self, chunks: list[KnowledgeChunk]) -> None:
        if not chunks:
            return
        collection = chunks[0].collection
        await self._append_jsonl(
            self._chunks_jsonl(collection),
            [asdict(c) for c in chunks],
            collection=collection,
        )

    async def load_chunks(
        self,
        collection: str,
        include_inactive: bool = False,
    ) -> list[KnowledgeChunk]:
        rows = await self._read_jsonl(self._chunks_jsonl(collection))
        chunks: list[KnowledgeChunk] = []
        for r in rows:
            if not include_inactive and not r.get("active", True):
                continue
            chunks.append(_chunk_from_dict(r))
        return chunks

    async def rewrite_chunks(self, collection: str, chunks: list[KnowledgeChunk]) -> None:
        """全量重写 chunks.jsonl（compact 用，带 .bak 归档，与 append 互斥）。"""
        path = self._chunks_jsonl(collection)

        # 与 _append_jsonl 共用 per-collection 锁，避免重写期间并发追加丢失
        async with self._collection_lock(collection):

            def _rewrite() -> None:
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_file():
                    bak = path.with_suffix(".jsonl.bak")
                    path.replace(bak)
                with path.open("w", encoding="utf-8") as f:
                    lock_file(f)
                    try:
                        for c in chunks:
                            f.write(json.dumps(asdict(c), ensure_ascii=False) + "\n")
                        f.flush()
                    finally:
                        unlock_file(f)

            await asyncio.to_thread(_rewrite)
            self._bump(collection)

    async def mark_doc_chunks_inactive(self, collection: str, doc_id: str) -> None:
        """删除文档时把其 chunks 置 active:false（内存 mask 重写）。"""
        chunks = await self.load_chunks(collection, include_inactive=True)
        changed = False
        for c in chunks:
            if c.doc_id == doc_id and c.active:
                c.active = False
                changed = True
        if changed:
            await self.rewrite_chunks(collection, chunks)

    # ── raw 全文 ───────────────────────────────────────────

    async def write_raw(self, collection: str, doc_id: str, text: str) -> None:
        path = self._raw_path(collection, doc_id)

        def _write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        await asyncio.to_thread(_write)

    async def read_raw(self, collection: str, doc_id: str) -> str | None:
        path = self._raw_path(collection, doc_id)

        def _read() -> str | None:
            if not path.is_file():
                return None
            return path.read_text(encoding="utf-8")

        return await asyncio.to_thread(_read)

    async def read_raw_head(self, collection: str, doc_id: str, limit: int = 1024) -> str | None:
        """读取 raw 开头 N 字符（列表内容预览用，避免整文件加载）。"""
        path = self._raw_path(collection, doc_id)

        def _read() -> str | None:
            if not path.is_file():
                return None
            with path.open(encoding="utf-8") as f:
                return f.read(limit)

        return await asyncio.to_thread(_read)

    async def delete_raw(self, collection: str, doc_id: str) -> None:
        path = self._raw_path(collection, doc_id)

        def _delete() -> None:
            if path.is_file():
                path.unlink()

        await asyncio.to_thread(_delete)

    # ── collection 生命周期 ──────────────────────────────────

    def collection_exists(self, collection: str) -> bool:
        """目录存在即视为 collection 存在（真相来源 = 目录）。"""
        return (self._base / collection).is_dir()

    def create_collection_dir(self, collection: str) -> None:
        """创建 collection 目录（sync，启动/建库时调用）。"""
        (self._base / collection).mkdir(parents=True, exist_ok=False)

    async def remove_collection_dir(self, collection: str) -> None:
        """安全删除 collection 目录（限 base 一级子目录，防路径穿越）。"""
        target = self._base / collection
        if target.resolve().parent != self._base.resolve():
            raise ValueError(f"非法 collection 目录: {collection!r}")
        if not target.is_dir():
            raise FileNotFoundError(f"collection 目录不存在: {collection}")

        def _rmtree() -> None:
            shutil.rmtree(target)

        await asyncio.to_thread(_rmtree)
        self._meta_cache.pop(collection, None)
        self._versions.pop(collection, None)
        logger.info("[KnowledgeStore] 已删除 collection 目录: %s", collection)

    def _meta_path(self, collection: str) -> Path:
        return self.collection_dir(collection) / "meta.json"

    def get_collection_meta(self, collection: str) -> CollectionMeta | None:
        """读 collection 元数据；目录不存在返回 None，无 meta.json 时合成默认。"""
        if not self.collection_exists(collection):
            return None
        cached = self._meta_cache.get(collection)
        if cached is not None:
            return cached
        meta = CollectionMeta(name=collection)
        path = self._meta_path(collection)
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                meta = CollectionMeta(
                    name=raw.get("name", collection),
                    description=raw.get("description", ""),
                    keywords=[
                        k for k in raw.get("keywords", []) if isinstance(k, str) and k.strip()
                    ],
                    created_at=raw.get("created_at", ""),
                    updated_at=raw.get("updated_at", ""),
                )
            except (json.JSONDecodeError, OSError):
                logger.warning("[KnowledgeStore] meta.json 损坏，使用默认元数据: %s", collection)
        self._meta_cache[collection] = meta
        return meta

    def list_collection_metas(self) -> list[CollectionMeta]:
        """扫目录列出全部 collection 元数据（无 meta 时合成默认）。"""
        return [
            m
            for name in self.list_collections()
            if (m := self.get_collection_meta(name)) is not None
        ]

    def write_collection_meta(self, meta: CollectionMeta) -> None:
        """原子写入 meta.json（sync：mkdir + 临时文件替换 + 清缓存 + bump）。"""
        path = self._meta_path(meta.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(meta), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        self._meta_cache.pop(meta.name, None)
        self._bump(meta.name)

    # ── 全局索引 / 统计 ─────────────────────────────────────

    def list_collections(self) -> list[str]:
        """列出所有 collection 目录名。"""
        if not self._base.is_dir():
            return []
        return sorted(d.name for d in self._base.iterdir() if d.is_dir())

    async def refresh_global_index(self) -> None:
        """公开：重建 data/knowledge/index.json（替代外部直触 _update_global_index）。"""
        await self._update_global_index()

    async def _update_global_index(self) -> None:
        """重建 data/knowledge/index.json（collections 概览）。"""
        collections: list[dict] = []
        for name in self.list_collections():
            active_docs = await self.load_documents(name)
            meta_path = self.collection_dir(name) / "vectors.meta.json"
            vmeta: dict = {}
            if meta_path.is_file():
                try:
                    vmeta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    pass
            collections.append(
                {
                    "name": name,
                    "doc_count": len(active_docs),
                    "chunk_count": vmeta.get("count", 0),
                    "embed_model": vmeta.get("model", ""),
                    "dim": vmeta.get("dim", 0),
                    "updated_at": datetime.now().isoformat(),
                }
            )

        index = {"collections": collections, "updated_at": datetime.now().isoformat()}

        def _write() -> None:
            self._base.mkdir(parents=True, exist_ok=True)
            tmp = self._base / "index.tmp.json"
            tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._index_path())

        await asyncio.to_thread(_write)

    async def get_stats(self, collection: str) -> dict:
        docs = await self.load_documents(collection)
        chunks = await self.load_chunks(collection, include_inactive=True)
        active_chunks = [c for c in chunks if c.active]
        return {
            "collection": collection,
            "doc_count": len(docs),
            "chunk_count": len(active_chunks),
            "status_summary": {
                s: sum(1 for d in docs if d.status == s)
                for s in ("pending", "embedding", "ready", "failed")
            },
        }


# ── dict → dataclass 转换 ──────────────────────────────────


def _doc_from_dict(r: dict) -> KnowledgeDocument:
    """从 JSONL 行构造 KnowledgeDocument（容忍缺失字段）。"""
    defaults = asdict(KnowledgeDocument())
    merged = {k: r.get(k, v) for k, v in defaults.items()}
    return KnowledgeDocument(**merged)


def _chunk_from_dict(r: dict) -> KnowledgeChunk:
    defaults = asdict(KnowledgeChunk())
    merged = {k: r.get(k, v) for k, v in defaults.items()}
    return KnowledgeChunk(**merged)
