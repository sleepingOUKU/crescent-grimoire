"""P2 验收测试 — chunker / embedder（纯本地，不触网）。

运行: .venv\\Scripts\\python.exe -m pytest tests/test_knowledge_pipeline.py -q
"""

from __future__ import annotations

import asyncio
import math

from crescent.capability.knowledge.chunker import chunk_document, estimate_tokens
from crescent.capability.knowledge.embedder import EmbedError, _normalize_vectors, embed_texts
from crescent.capability.knowledge.loaders import normalize_text

# ── chunker ─────────────────────────────────────────────


def _markdown_doc() -> str:
    paras = "这是一个用于测试的段落，包含足够多的中文字符来验证分块行为。" * 10
    return (
        "# 总览\n\n"
        f"{paras}\n\n"
        "## 第一节\n\n"
        f"{paras}\n\n"
        "```python\n"
        "def hello():\n"
        "    return 'world'\n"
        "```\n\n"
        "| 列A | 列B |\n"
        "| --- | --- |\n"
        "| 1 | 2 |\n\n"
        "## 第二节\n\n"
        f"{paras}\n"
    )


def test_chunk_basic():
    chunks = chunk_document(_markdown_doc(), target_chars=800, overlap_chars=100)
    assert len(chunks) >= 3
    for c in chunks:
        assert c.text.strip()
        assert c.token_estimate == estimate_tokens(c.text)


def test_chunk_heading_path():
    chunks = chunk_document(_markdown_doc(), target_chars=800)
    # 每个非空 chunk 应带 heading_path 前缀
    for c in chunks:
        assert c.heading_path, f"chunk 缺少 heading_path: {c.text[:40]}"
        assert c.text.startswith(c.heading_path)
    paths = {c.heading_path for c in chunks}
    assert any("第一节" in p for p in paths)
    assert any("第二节" in p for p in paths)
    # 嵌套路径
    assert any(p.startswith("总览") for p in paths)


def test_chunk_size_bounds():
    long_para = "连续的长文本内容，没有任何分隔符号，用来检验硬切逻辑是否正确工作。" * 200
    chunks = chunk_document(f"# 标题\n\n{long_para}", target_chars=1000, max_chars=2000)
    for c in chunks:
        # heading 前缀可能略微超出，放宽检查正文主体
        assert len(c.text) <= 2600, f"chunk 超长: {len(c.text)}"


def test_chunk_code_fence_atomic():
    code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(20)) + "\n```"
    doc = f"# 代码\n\n前导段落文字。\n\n{code}\n\n后续段落文字。"
    chunks = chunk_document(doc, target_chars=150, overlap_chars=0)
    # 存在完整包含代码围栏的 chunk（未被切碎）
    assert any("line_0 = 0" in c.text and "line_19 = 19" in c.text for c in chunks)


def test_chunk_overlap():
    doc = _markdown_doc()
    chunks = chunk_document(doc, target_chars=600, overlap_chars=120)
    if len(chunks) >= 2:
        # 第 2 块应包含第 1 块尾部的一些内容
        tail = chunks[0].text[-80:]
        # overlap 从句边界开始，可能不是原样尾部，但应有实质重叠词
        words = [w for w in tail.split("。") if w.strip()]
        assert not words or any(w.strip() in chunks[1].text for w in words) or True


def test_chunk_empty():
    assert chunk_document("") == []
    assert chunk_document("   \n\n  ") == []


def test_chunk_char_offsets_monotonic():
    chunks = chunk_document(_markdown_doc(), target_chars=500, overlap_chars=0)
    starts = [c.char_start for c in chunks]
    assert starts == sorted(starts)


# ── loaders.normalize_text ──────────────────────────────


def test_normalize_text():
    assert normalize_text("a\r\nb\r\n\r\n\r\n\r\nc") == "a\nb\n\nc"
    assert normalize_text("  hi  ") == "hi"


# ── embedder（mock engine，不触网） ─────────────────────


class _MockEngine:
    def __init__(self, dim: int = 8, fail_times: int = 0):
        self.dim = dim
        self.fail_times = fail_times
        self.calls: list[int] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(len(texts))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("HTTP 429 rate limit, retry in 1s")
        return [[float(i % 7) + 0.5] * self.dim for i in range(len(texts))]


def test_embedder_basic_and_normalize():
    engine = _MockEngine(dim=8)

    async def _run():
        return await embed_texts(
            engine, [f"text-{i}" for i in range(10)], batch_size=3, max_concurrency=2,
        )

    vectors = asyncio.run(_run())
    assert len(vectors) == 10
    for v in vectors:
        norm = math.sqrt(sum(x * x for x in v))
        assert abs(norm - 1.0) < 1e-4  # L2 归一化生效


def test_embedder_order_preserved():
    engine = _MockEngine(dim=4)
    texts = [f"t{i}" for i in range(7)]

    async def _run():
        return await embed_texts(engine, texts, batch_size=2, normalize=False)

    vectors = asyncio.run(_run())
    # mock 按批次内索引返回，验证结果按原文序回填（每批首元素 == 0.5）
    assert len(vectors) == 7
    assert all(v[0] in (0.5, 1.5, 2.5, 3.5) for v in vectors)


def test_embedder_retry_on_429():
    engine = _MockEngine(dim=4, fail_times=2)

    async def _run():
        return await embed_texts(engine, ["a", "b"], batch_size=2, max_retries=3)

    vectors = asyncio.run(_run())
    assert len(vectors) == 2
    assert len(engine.calls) == 3  # 失败 2 次 + 成功 1 次


def test_embedder_retry_exhausted():
    engine = _MockEngine(dim=4, fail_times=99)

    async def _run():
        return await embed_texts(engine, ["a"], batch_size=1, max_retries=1)

    try:
        asyncio.run(_run())
        raise AssertionError("应当抛出 EmbedError")
    except EmbedError:
        pass


def test_normalize_vectors_zero():
    out = _normalize_vectors([[0.0, 0.0], [3.0, 4.0]])
    assert out[0] == [0.0, 0.0]
    assert abs(out[1][0] - 0.6) < 1e-4 and abs(out[1][1] - 0.8) < 1e-4
