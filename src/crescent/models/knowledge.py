"""知识库（RAG）数据模型。

KnowledgeDocument: 知识库文档元数据
KnowledgeChunk:    文档分块元数据（不含向量）
RetrievedChunk:    检索结果条目（含相关性分数）
CollectionMeta:    知识库（collection）元数据（meta.json）
RouteDecision:     多库路由决策结果

设计文档: docs/设计文档/知识库与RAG.md
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from crescent.utils.id_generator import generate_id


def generate_doc_id() -> str:
    """生成文档唯一标识。"""
    return f"doc_{generate_id()}"


@dataclass
class KnowledgeDocument:
    """知识库文档元数据。"""

    doc_id: str = field(default_factory=generate_doc_id)
    collection: str = "default"
    title: str = ""
    source_type: str = "file"  # file | url | text
    source_uri: str = ""
    content_hash: str = ""  # sha256(归一化正文) — 去重键
    mime: str = ""
    size_bytes: int = 0
    chunk_count: int = 0
    embed_model: str = ""  # 模型指纹，换模型后拒绝检索
    embed_dim: int = 0
    tags: list[str] = field(default_factory=list)
    status: str = "ready"  # pending | embedding | ready | failed
    error: str = ""
    active: bool = True
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = ""


@dataclass
class KnowledgeChunk:
    """文档分块元数据（向量存于 vectors.f32，按 vector_row 行号关联）。"""

    chunk_id: str = ""  # f"{doc_id}#{ordinal:04d}"
    doc_id: str = ""
    collection: str = "default"
    ordinal: int = 0
    text: str = ""
    heading_path: str = ""  # "3 渠道体系 > 3.2 QQ 配置"
    char_start: int = 0
    char_end: int = 0
    token_estimate: int = 0
    title: str = ""  # 冗余，检索直出引用免二次查表
    source_uri: str = ""
    tags: list[str] = field(default_factory=list)
    vector_row: int = -1  # vectors.f32 中的行号
    active: bool = True
    ts: str = field(default_factory=lambda: datetime.now().isoformat())


@dataclass
class CollectionMeta:
    """知识库（collection）元数据 — 落盘于 {collection}/meta.json。

    派生统计（doc_count/chunk_count/embed_model）不放这里，由 store.get_stats() 提供。
    """

    name: str = ""
    description: str = ""
    keywords: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = ""


@dataclass
class RouteDecision:
    """多库路由决策结果。

    method 取值: empty | single | keyword | llm | fanout
    """

    collections: list[str] = field(default_factory=list)
    method: str = "empty"
    reason: str = ""
    scores: dict[str, float] = field(default_factory=dict)


@dataclass
class RetrievedChunk:
    """检索结果条目。"""

    chunk_id: str = ""
    doc_id: str = ""
    collection: str = "default"
    title: str = ""
    heading_path: str = ""
    source_uri: str = ""
    text: str = ""
    relevance_score: float = 0.0  # rerank 分数（降级时为 RRF 分数）
    retrieval_method: str = ""  # rerank | rrf | dense | bm25
