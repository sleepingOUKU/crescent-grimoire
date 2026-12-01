"""Token estimation and text truncation utilities."""

from __future__ import annotations

import re

# CJK 统一表意文字（含扩展 A）+ 兼容表意文字 + CJK 标点 + 全角符号
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


def estimate_tokens(text: str) -> int:
    """估算 token 数量：CJK 字符按 1 token/字，其余按 4 字符/token。

    中文分词器下 CJK 字符约 0.6–1.5 token/字，取 1.0 偏保守（略高估），
    高估比低估安全 — 会更早触发压缩，避免真实 token 溢出窗口。
    """
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return max(1, cjk + other // 4)


# 截断时保留的尾部字符数：工具的行范围/续读指引、错误退出码等元信息通常在末尾，不能丢
TRUNCATE_TAIL_CHARS = 800


def truncate_text(text: str, max_chars: int, suffix: str = "... [截断]") -> str:
    """截断文本至指定字符数，保留头尾并在中间标注省略量。

    尾部保留很重要：工具（如 file_read）的行范围、剩余行数、续读指引等
    元信息通常附在结果末尾，仅保留头部 + 截断标记会让 LLM 无法得知如何继续。
    预算过小（容不下尾部 + 最少 200 字符头部）时退化为仅头部截断并标注总量。
    """
    if len(text) <= max_chars:
        return text
    total = len(text)
    if max_chars <= TRUNCATE_TAIL_CHARS + 200:
        return text[:max_chars] + f"{suffix}（仅显示前 {max_chars} 字符，共 {total} 字符）"
    head_chars = max_chars - TRUNCATE_TAIL_CHARS
    omitted = total - head_chars - TRUNCATE_TAIL_CHARS
    return (
        text[:head_chars]
        + f"\n... [中间已省略 {omitted} 字符（原文共 {total} 字符），保留尾部如下] ...\n"
        + text[-TRUNCATE_TAIL_CHARS:]
    )


def truncate_tool_result(tool_name: str, result: str, max_chars: int = 5000) -> str:
    """按工具类型应用不同截断策略。

    - file_read: 保留前 max_chars 字符
    - command_executor: 保留末尾 max_chars/2 字符（输出尾部最有用）
    - web_search: 保留前 3 条结果
    - 其他: 保留前 max_chars 字符
    """
    if len(result) <= max_chars:
        return result
    if tool_name == "command_executor":
        half = max_chars // 2
        return "... [截断] ..." + result[-half:]
    if tool_name == "web_search":
        parts = result.split("\n\n")
        truncated = "\n\n".join(parts[:3])
        if len(truncated) > max_chars:
            truncated = truncated[:max_chars] + "... [截断]"
        return truncated
    return result[:max_chars] + "... [截断]"
