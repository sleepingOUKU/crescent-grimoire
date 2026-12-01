"""知识库子包 — 文档摄入、分块、向量化、检索、门面。

模块划分:
  loaders.py          文件/URL → 纯文本
  chunker.py          递归字符分块（heading_path + 代码块/表格原子单元）
  embedder.py         批量 embed（限流 + 重试 + L2 归一化）
  retriever.py        BM25 + dense + RRF + rerank
  knowledge_manager.py 门面，唯一对外入口
"""

from crescent.capability.knowledge.knowledge_manager import KnowledgeManager
from crescent.capability.knowledge.retriever import KnowledgeRetriever

__all__ = ["KnowledgeManager", "KnowledgeRetriever"]
