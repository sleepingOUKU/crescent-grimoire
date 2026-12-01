"""分词工具 — jieba 分词 + 去标点/空白（retriever / router 共用）。"""

from __future__ import annotations

import re

import jieba

_TOKEN_DROP_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def tokenize(text: str) -> list[str]:
    """jieba 分词 + 去标点/空白（保留中英 token）。"""
    return [t for t in jieba.lcut(text.lower()) if t.strip() and not _TOKEN_DROP_RE.fullmatch(t)]
