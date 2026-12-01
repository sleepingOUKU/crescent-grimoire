"""批量向量化器 — 限流 + 指数退避重试 + L2 归一化。

职责: 把分块文本批量送入 LLMEngine.embed()，返回与输入等长的向量列表。

设计要点:
  - batch_size 分批（API 单次上限保护）
  - Semaphore(max_concurrency) 限流（避免 429）
  - 指数退避重试（max_retries 次，429 优先读取 Retry-After 语义的等待）
  - normalize=True 做 L2 归一化 → 归一化向量点积即余弦，VectorStore 免再算

设计文档: docs/设计文档/知识库与RAG.md §4.4
"""

from __future__ import annotations

import asyncio
import logging
import math
import re

import numpy as np

logger = logging.getLogger(__name__)

# 429 响应中常见的限流提示（提取等待秒数用）
_RATE_LIMIT_SECONDS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:s|seconds?|秒)", re.IGNORECASE)


class EmbedError(Exception):
    """向量化失败。"""


def _normalize_vectors(vectors: list[list[float]]) -> list[list[float]]:
    """L2 归一化（零向量保持原样，避免除零）。"""
    arr = np.asarray(vectors, dtype=np.float32)
    if arr.size == 0:
        return []
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (arr / norms).tolist()


def _extract_retry_after(exc: Exception) -> float | None:
    """从异常信息中提取建议等待秒数（429 场景）。"""
    m = _RATE_LIMIT_SECONDS_RE.search(str(exc))
    if m:
        try:
            return min(float(m.group(1)), 60.0)
        except ValueError:
            pass
    return None


def _is_rate_limited(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "429" in msg or "rate limit" in msg or "too many requests" in msg or "限流" in msg


async def embed_texts(
    engine,
    texts: list[str],
    *,
    batch_size: int = 16,
    max_concurrency: int = 2,
    max_retries: int = 3,
    normalize: bool = True,
) -> list[list[float]]:
    """批量向量化。

    Args:
        engine: LLMEngine 实例（调用其 embed() 协程）
        texts: 待向量化文本（非空）
        batch_size: 单次 API 请求条数
        max_concurrency: 并发请求数上限
        max_retries: 单批最大重试次数
        normalize: 是否 L2 归一化

    Returns:
        与 texts 等长的向量列表。

    Raises:
        EmbedError: 重试耗尽或返回数量不匹配。
    """
    if not texts:
        return []
    batch_size = max(1, batch_size)
    max_concurrency = max(1, max_concurrency)

    batches: list[tuple[int, list[str]]] = [
        (i, texts[i : i + batch_size]) for i in range(0, len(texts), batch_size)
    ]
    results: list[list[float] | None] = [None] * len(texts)
    semaphore = asyncio.Semaphore(max_concurrency)

    async def _run_batch(offset: int, batch: list[str], batch_no: int) -> None:
        async with semaphore:
            last_exc: Exception | None = None
            for attempt in range(max_retries + 1):
                try:
                    vectors = await engine.embed(batch)
                    if len(vectors) != len(batch):
                        raise EmbedError(
                            f"embed 返回数量不匹配: 期望 {len(batch)}, 实际 {len(vectors)}"
                        )
                    for i, vec in enumerate(vectors):
                        results[offset + i] = vec
                    logger.debug(
                        "[Embedder] 批次 %d/%d 完成 (%d 条)",
                        batch_no,
                        len(batches),
                        len(batch),
                    )
                    return
                except Exception as e:  # noqa: BLE001 — 重试所有 API 错误
                    last_exc = e
                    if attempt >= max_retries:
                        break
                    # 429 优先读提示的等待时间，否则指数退避: 1s, 2s, 4s...
                    if _is_rate_limited(e):
                        wait = _extract_retry_after(e) or min(2.0**attempt, 30.0)
                    else:
                        wait = min(2.0**attempt, 30.0)
                    logger.warning(
                        "[Embedder] 批次 %d/%d 第 %d 次失败 (%s)，%.1fs 后重试",
                        batch_no,
                        len(batches),
                        attempt + 1,
                        e,
                        wait,
                    )
                    await asyncio.sleep(wait)
            raise EmbedError(
                f"批次 {batch_no}/{len(batches)} 重试 {max_retries} 次后仍失败: {last_exc}",
            ) from last_exc

    await asyncio.gather(*[_run_batch(off, b, no + 1) for no, (off, b) in enumerate(batches)])

    missing = [i for i, v in enumerate(results) if v is None]
    if missing:
        raise EmbedError(f"{len(missing)} 条文本未获得向量（首批索引: {missing[0]}）")

    vectors = results  # type: ignore[assignment]
    if normalize:
        vectors = _normalize_vectors(vectors)
    return vectors


async def embed_query(engine, query: str, *, normalize: bool = True) -> list[float]:
    """单条查询向量化（检索时调用）。"""
    vectors = await embed_texts(engine, [query], batch_size=1, normalize=normalize)
    return vectors[0]


def sanity_check(vectors: list[list[float]], expected_dim: int) -> bool:
    """维度一致性快速校验（NaN / 维度不匹配返回 False）。"""
    for v in vectors:
        if len(v) != expected_dim:
            return False
        if any(math.isnan(x) for x in v[:8]):
            return False
    return True
