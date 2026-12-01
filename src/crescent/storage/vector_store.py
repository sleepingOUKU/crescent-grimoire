"""VectorStore — 裸 float32 向量存储（JSONL 哲学 + numpy 暴力检索）。

磁盘布局（每 collection 独立）:
    {collection_dir}/vectors.f32        裸 float32 连续块，行序 == vector_row
    {collection_dir}/vectors.meta.json  {dim, count, model, normalized, updated_at}

设计要点:
  - 追加 O(1)：tobytes() 直接 append，跨平台文件锁保护（utils/file_lock）
  - 读取懒加载到内存（np.fromfile 读后关句柄，Windows 友好），append 后缓存失效
  - 已归一化向量点积即余弦相似度
  - compact：按 active mask 重写 .f32 + 重排 vector_row（调用方负责重排元数据）

设计文档: docs/设计文档/知识库与RAG.md §4.2
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path

import numpy as np

from crescent.utils.file_lock import lock_file, unlock_file

logger = logging.getLogger(__name__)


class VectorStore:
    """裸 float32 向量文件存储。

    每个 collection 对应一个 VectorStore 实例，管理一对文件:
    vectors.f32 + vectors.meta.json。
    """

    def __init__(self, collection_dir: str | Path, dim: int = 1024, model: str = "") -> None:
        """初始化向量存储。

        Args:
            collection_dir: collection 目录（vectors.f32 所在目录）
            dim: 向量维度（首次写入时固化到 meta）
            model: embedding 模型指纹
        """
        self._dir = Path(collection_dir)
        self._vectors_path = self._dir / "vectors.f32"
        self._meta_path = self._dir / "vectors.meta.json"
        self._dim = dim
        self._model = model
        self._matrix: np.ndarray | None = None  # 懒加载缓存
        self._count: int = -1  # -1 表示未加载 meta
        # 实例级操作锁：串行化 count→append→save_meta 与 compact→rewrite→save_meta，
        # 防止并发 append 时 meta 行数与实际不符、compact 覆盖并发追加数据
        self._op_lock: asyncio.Lock = asyncio.Lock()

    # ── 元数据 ─────────────────────────────────────────────

    async def load_meta(self) -> dict:
        """读取 meta（不存在则按构造参数生成默认值）。"""
        if not self._meta_path.is_file():
            self._count = 0
            return {"dim": self._dim, "count": 0, "model": self._model, "normalized": True}

        def _read() -> dict:
            try:
                return json.loads(self._meta_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                logger.warning("[VectorStore] meta 损坏，重建默认: %s", self._meta_path)
                return {"dim": self._dim, "count": 0, "model": self._model, "normalized": True}

        meta = await asyncio.to_thread(_read)
        self._dim = meta.get("dim", self._dim)
        self._model = meta.get("model", self._model)
        self._count = meta.get("count", 0)
        return meta

    async def _save_meta(self, count: int) -> None:
        meta = {
            "dim": self._dim,
            "count": count,
            "model": self._model,
            "normalized": True,
            "updated_at": datetime.now().isoformat(),
        }

        from crescent.utils.id_generator import generate_id

        tmp = self._meta_path.parent / f"{self._meta_path.stem}.{generate_id()}.tmp"

        def _write() -> None:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._meta_path)

        await asyncio.to_thread(_write)
        self._count = count
        self._invalidate_matrix()

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def model(self) -> str:
        return self._model

    async def count(self) -> int:
        """当前向量行数。"""
        if self._count < 0:
            await self.load_meta()
        return self._count

    # ── 写入 ───────────────────────────────────────────────

    async def append(self, vectors: list[list[float]] | np.ndarray) -> tuple[int, int]:
        """追加一批向量，返回 (起始行号, 追加条数)。

        count→写盘→更新 meta 整段在实例锁内完成，杜绝并发 append 的
        meta 行数竞态；写盘另有跨平台文件锁保护。
        向量为零长度时直接返回 (当前行数, 0)。
        """
        arr = np.asarray(vectors, dtype=np.float32)
        if arr.size == 0:
            return await self.count(), 0
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        if arr.shape[1] != self._dim:
            raise ValueError(f"向量维度不匹配: 期望 {self._dim}, 实际 {arr.shape[1]}")

        async with self._op_lock:
            start_row = await self.count()
            blob = arr.tobytes()

            def _append() -> None:
                self._dir.mkdir(parents=True, exist_ok=True)
                with self._vectors_path.open("ab") as f:
                    lock_file(f)
                    try:
                        f.write(blob)
                        f.flush()
                    finally:
                        unlock_file(f)

            await asyncio.to_thread(_append)
            new_count = start_row + arr.shape[0]
            await self._save_meta(new_count)
            logger.debug("[VectorStore] append %d 行 → count=%d", arr.shape[0], new_count)
            return start_row, arr.shape[0]

    # ── 读取 / 检索 ─────────────────────────────────────────

    def _invalidate_matrix(self) -> None:
        self._matrix = None

    async def load(self) -> np.ndarray:
        """懒加载全量矩阵到内存（读后关闭文件句柄，Windows 友好）。

        空文件返回 (0, dim) 空矩阵。目标规模（1万×1024=40MB）全内存驻留可接受。
        """
        if self._matrix is not None:
            return self._matrix
        count = await self.count()
        dim = self._dim
        vectors_path = self._vectors_path

        def _load() -> np.ndarray:
            if count <= 0 or not vectors_path.is_file():
                return np.empty((0, dim), dtype=np.float32)
            size = vectors_path.stat().st_size
            actual = size // (dim * 4)
            if actual < count:
                logger.warning(
                    "[VectorStore] vectors.f32 实际行数 %d < meta count %d，按实际加载",
                    actual,
                    count,
                )
            if actual <= 0:
                return np.empty((0, dim), dtype=np.float32)
            arr = np.fromfile(vectors_path, dtype=np.float32)
            return arr.reshape(actual, dim)

        self._matrix = await asyncio.to_thread(_load)
        return self._matrix

    async def search(
        self,
        query_vector: list[float] | np.ndarray,
        top_k: int = 40,
    ) -> list[tuple[int, float]]:
        """余弦相似度 top-k 暴力检索（向量已归一化，点积即余弦）。

        Returns:
            [(vector_row, score)]，按 score 降序。
        """
        q = np.asarray(query_vector, dtype=np.float32).reshape(-1)
        matrix = await self.load()
        if matrix.shape[0] == 0:
            return []
        scores = matrix @ q
        k = min(top_k, scores.shape[0])
        # argpartition O(n) 取 top-k 再排序
        part = np.argpartition(-scores, k - 1)[:k] if k < scores.shape[0] else np.arange(k)
        part = part[np.argsort(-scores[part])]
        return [(int(i), float(scores[i])) for i in part]

    async def get_rows(self, rows: list[int]) -> np.ndarray:
        """按行号读取向量（供 reindex / 调试）。"""
        matrix = await self.load()
        valid = [r for r in rows if 0 <= r < matrix.shape[0]]
        if not valid:
            return np.empty((0, self._dim), dtype=np.float32)
        return np.asarray(matrix[valid], dtype=np.float32)

    # ── 压缩 ───────────────────────────────────────────────

    async def compact(self, keep_rows: list[int]) -> dict[int, int]:
        """重写 vectors.f32 仅保留 keep_rows 中的行。

        与 append 互斥（同一实例锁），防止重写期间并发追加的行被覆盖。

        Returns:
            旧行号 → 新行号 的映射（调用方用于重排 chunk.vector_row）。
        """
        async with self._op_lock:
            keep_sorted = sorted({r for r in keep_rows if r >= 0})
            matrix = await self.load()
            self._invalidate_matrix()  # 释放引用，避免 Windows 下文件占用
            valid = [r for r in keep_sorted if r < matrix.shape[0]]
            kept = (
                np.asarray(matrix[valid], dtype=np.float32)
                if valid
                else np.empty((0, self._dim), dtype=np.float32)
            )
            mapping = {old: new for new, old in enumerate(valid)}

            def _rewrite() -> None:
                self._dir.mkdir(parents=True, exist_ok=True)
                bak = self._vectors_path.with_suffix(".f32.bak")
                if self._vectors_path.is_file():
                    self._vectors_path.replace(bak)
                with self._vectors_path.open("wb") as f:
                    lock_file(f)
                    try:
                        f.write(kept.tobytes())
                        f.flush()
                    finally:
                        unlock_file(f)

            await asyncio.to_thread(_rewrite)
            await self._save_meta(kept.shape[0])
            logger.info("[VectorStore] compact: %d → %d 行", matrix.shape[0], kept.shape[0])
            return mapping
