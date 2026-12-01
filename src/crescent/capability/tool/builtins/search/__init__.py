"""Search module — provider 注册表 + meta 驱动的多源搜索引擎。

统一搜索接口，支持自动降级与熔断：
- 内置兜底：Bing CN、百度（无需配置）
- API 搜索源：Bocha、Tavily、豆包搜索（各自声明配置字段）

工具层（web_search）仅依赖 SearchEngine 门面，不感知任何具体 provider 实现。
"""

from .base import (
    ConfigField,
    SearchProvider,
    SearchProviderMeta,
    SearchResponse,
    SearchResult,
)
from .engine import SearchEngine, reset_circuit_state
from .registry import SEARCH_PROVIDER_REGISTRY

__all__ = [
    "ConfigField",
    "SearchProvider",
    "SearchProviderMeta",
    "SearchResponse",
    "SearchResult",
    "SearchEngine",
    "reset_circuit_state",
    "SEARCH_PROVIDER_REGISTRY",
]
