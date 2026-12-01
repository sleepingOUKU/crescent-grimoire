"""递归字符分块器（纯函数，易测）。

策略（2026 基准：递归字符分块胜过语义分块）:
  1. 按 ^#{1,6} 标题维护 heading 栈生成 heading_path
  2. 代码块 ``` 与 Markdown 表格为原子单元，仅超 max_chars 才硬切
  3. 递归分隔符 ["\n\n","\n","。","！","？","；",". "," ",""] 切到 target_chars
  4. overlap 从上一块尾部按句边界回退
  5. 每块正文前置 heading_path 一行（既进 embedding 又进 BM25）
  6. < min_chars 的碎块并入前一块

设计文档: docs/设计文档/知识库与RAG.md §4.4
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_TABLE_ROW_RE = re.compile(r"^\s*\|.+\|\s*$")
_SEPARATORS = ["\n\n", "\n", "。", "！", "？", "；", ". ", " ", ""]
_SENTENCE_ENDS = "。！？；\n"


@dataclass
class RawChunk:
    """分块结果（未向量化）。"""

    text: str = ""
    heading_path: str = ""
    char_start: int = 0
    char_end: int = 0
    token_estimate: int = 0


def estimate_tokens(text: str) -> int:
    """中文场景 token 估算（约 1.5 字符/token，避免 len//4 严重低估）。"""
    return max(1, round(len(text) / 1.5))


def chunk_document(
    text: str,
    target_chars: int = 1000,
    overlap_chars: int = 150,
    min_chars: int = 120,
    max_chars: int = 2000,
) -> list[RawChunk]:
    """对归一化正文做递归分块。

    Returns:
        RawChunk 列表（text 已前置 heading_path 行）。
    """
    if not text.strip():
        return []

    units = _split_units(text)
    packed = _pack_units(units, target_chars, max_chars)
    merged = _merge_small(packed, min_chars, max_chars)
    result = _apply_overlap(merged, overlap_chars)

    chunks: list[RawChunk] = []
    for body, heading_path, start, end in result:
        prefixed = f"{heading_path}\n{body}" if heading_path else body
        chunks.append(
            RawChunk(
                text=prefixed,
                heading_path=heading_path,
                char_start=start,
                char_end=end,
                token_estimate=estimate_tokens(prefixed),
            )
        )
    return chunks


# ── Step 1: 原子单元切分 ──────────────────────────────────


def _line_offsets(lines: list[str]) -> list[int]:
    """每行在原文中的起始字符偏移（含换行符计长）。"""
    offsets: list[int] = []
    acc = 0
    for line in lines:
        offsets.append(acc)
        acc += len(line) + 1
    return offsets


def _split_units(text: str) -> list[tuple[str, str, int, int]]:
    """索引循环实现：正文 → 原子单元列表 [(单元文本, heading_path, start, end)]。

    - Markdown 标题行更新 heading 栈，标题行本身并入后续段落开头
    - 代码围栏块与表格块为原子单元
    - 其余行按连续性累积为段落单元
    """
    lines = text.split("\n")
    offsets = _line_offsets(lines)

    units: list[tuple[str, str, int, int]] = []
    heading_stack: list[tuple[int, str]] = []
    current_heading = ""

    buf: list[str] = []
    buf_idx: list[int] = []

    def flush() -> None:
        if not buf:
            return
        body = "\n".join(buf).strip("\n")
        if body.strip():
            start = offsets[buf_idx[0]]
            end = offsets[buf_idx[-1]] + len(lines[buf_idx[-1]])
            units.append((body, current_heading, start, end))
        buf.clear()
        buf_idx.clear()

    def set_heading(level: int, title: str) -> None:
        nonlocal current_heading
        while heading_stack and heading_stack[-1][0] >= level:
            heading_stack.pop()
        heading_stack.append((level, title))
        current_heading = " > ".join(t for _, t in heading_stack)

    def append_block(block_start: int, block_end: int) -> None:
        """把 [block_start, block_end] 行区间作为一个原子单元追加。"""
        body = "\n".join(lines[block_start : block_end + 1])
        units.append(
            (
                body,
                current_heading,
                offsets[block_start],
                offsets[block_end] + len(lines[block_end]),
            )
        )

    n = len(lines)
    i = 0
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # 标题行
        m = _HEADING_RE.match(line)
        if m:
            flush()
            set_heading(len(m.group(1)), m.group(2).strip())
            buf.append(line)
            buf_idx.append(i)
            i += 1
            continue

        # 代码围栏（原子单元）
        if stripped.startswith("```"):
            flush()
            j = i + 1
            while j < n and not lines[j].strip().startswith("```"):
                j += 1
            block_end = min(j, n - 1)
            append_block(i, block_end)
            i = block_end + 1
            continue

        # 表格块（连续 | 行，原子单元）
        if _TABLE_ROW_RE.match(line):
            flush()
            j = i
            while j < n and _TABLE_ROW_RE.match(lines[j]):
                j += 1
            block_end = j - 1
            append_block(i, block_end)
            i = block_end + 1
            continue

        # 空行：结束当前段落单元
        if not stripped:
            flush()
            i += 1
            continue

        # 普通行累积
        buf.append(line)
        buf_idx.append(i)
        i += 1

    flush()
    return units


# ── Step 2: 递归切分过大单元 + 装箱 ──────────────────────


def _recursive_split(text: str, target: int, sep_level: int = 0) -> list[str]:
    """递归分隔符切分，每段尽量接近 target 且不超过 target（最后一段除外）。"""
    if len(text) <= target or sep_level >= len(_SEPARATORS) - 1:
        # 无更细分隔符：字符级硬切
        if len(text) <= target:
            return [text]
        return [text[k : k + target] for k in range(0, len(text), target)]

    sep = _SEPARATORS[sep_level]
    if not sep:
        return [text[k : k + target] for k in range(0, len(text), target)]

    parts = text.split(sep)
    if len(parts) == 1:
        return _recursive_split(text, target, sep_level + 1)

    result: list[str] = []
    current = ""
    for idx, part in enumerate(parts):
        piece = part if idx == len(parts) - 1 else part + sep
        if not current:
            if len(piece) > target:
                result.extend(_recursive_split(piece, target, sep_level + 1))
            else:
                current = piece
            continue
        if len(current) + len(piece) <= target:
            current += piece
        else:
            result.append(current)
            if len(piece) > target:
                result.extend(_recursive_split(piece, target, sep_level + 1))
                current = ""
            else:
                current = piece
    if current:
        result.append(current)
    return [r for r in result if r.strip()]


def _pack_units(
    units: list[tuple[str, str, int, int]],
    target_chars: int,
    max_chars: int,
) -> list[tuple[str, str, int, int]]:
    """把原子单元装箱成 chunk：贪心累积到 target，超限换块；heading 变化强制换块。"""
    chunks: list[tuple[str, str, int, int]] = []
    cur_parts: list[str] = []
    cur_len = 0
    cur_heading = ""
    cur_start = -1
    cur_end = 0

    def flush() -> None:
        nonlocal cur_parts, cur_len, cur_start
        if cur_parts:
            chunks.append(("\n\n".join(cur_parts), cur_heading, cur_start, cur_end))
        cur_parts = []
        cur_len = 0
        cur_start = -1

    for body, heading, start, end in units:
        # heading 变化 → 强制换块，保证 heading_path 精确
        if heading != cur_heading and cur_parts:
            flush()

        # 原子单元超过 max_chars → 递归切分
        if len(body) > max_chars:
            if cur_parts:
                flush()
            pieces = _recursive_split(body, target_chars)
            for piece in pieces:
                chunks.append((piece, heading, start, end))
            continue

        piece_len = len(body) + (2 if cur_parts else 0)
        if cur_len + piece_len > target_chars and cur_parts:
            flush()

        if cur_start < 0:
            cur_start = start
        cur_heading = heading
        cur_parts.append(body)
        cur_len += piece_len
        cur_end = end

        # 已接近上限，立即落块
        if cur_len >= target_chars:
            flush()

    flush()
    return chunks


# ── Step 3: 碎块合并 ─────────────────────────────────────


def _merge_small(
    chunks: list[tuple[str, str, int, int]],
    min_chars: int,
    max_chars: int,
) -> list[tuple[str, str, int, int]]:
    """< min_chars 的碎块并入前一块（不超过 max_chars 时）。"""
    result: list[tuple[str, str, int, int]] = []
    for body, heading, start, end in chunks:
        if result and len(body) < min_chars:
            prev_body, prev_heading, prev_start, prev_end = result[-1]
            # 同 heading 且合并后不超限才并
            if prev_heading == heading and len(prev_body) + len(body) + 2 <= max_chars:
                result[-1] = (
                    prev_body + "\n\n" + body,
                    prev_heading,
                    prev_start,
                    end,
                )
                continue
        result.append((body, heading, start, end))
    return result


# ── Step 4: overlap ──────────────────────────────────────


def _apply_overlap(
    chunks: list[tuple[str, str, int, int]],
    overlap_chars: int,
) -> list[tuple[str, str, int, int]]:
    """每块开头补上一块尾部 overlap（从句子边界开始，避免半句话）。"""
    if overlap_chars <= 0 or len(chunks) <= 1:
        return chunks

    result: list[tuple[str, str, int, int]] = [chunks[0]]
    for idx in range(1, len(chunks)):
        body, heading, start, end = chunks[idx]
        prev_body = chunks[idx - 1][0]
        tail = prev_body[-overlap_chars:]
        # 从尾部开头找第一个句边界，其后开始作为 overlap
        cut = 0
        for k, ch in enumerate(tail):
            if ch in _SENTENCE_ENDS and k < len(tail) - 1:
                cut = k + 1
                break
        overlap = tail[cut:].strip()
        # overlap 与当前块开头重复则跳过
        if overlap and not body.startswith(overlap):
            body = overlap + "\n\n" + body
        result.append((body, heading, start, end))
    return result
