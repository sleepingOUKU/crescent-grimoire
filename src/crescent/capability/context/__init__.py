"""context 子包 — 上下文组装、压缩、记忆提取与缓存。"""

from crescent.capability.context.base import BaseContextStrategy, StrategyMeta
from crescent.capability.context.context_manager import ContextManager
from crescent.capability.context.memory_extractor import MemoryExtractor
from crescent.capability.context.memory_store import MemoryStore
from crescent.capability.context.pipeline import ContextPipeline
from crescent.capability.context.registry import ContextRegistry
from crescent.capability.context.strategies import (
    TaskContextStrategy,
    register_strategies,
)
from crescent.capability.context.token_utils import (
    estimate_tokens,
    truncate_text,
    truncate_tool_result,
)

__all__ = [
    "estimate_tokens",
    "truncate_text",
    "truncate_tool_result",
    "MemoryStore",
    "ContextManager",
    "MemoryExtractor",
    "StrategyMeta",
    "BaseContextStrategy",
    "ContextRegistry",
    "ContextPipeline",
    "TaskContextStrategy",
    "register_strategies",
]
