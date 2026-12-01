"""搜索 provider 注册表 — 引擎与 Web API 均只依赖此注册表，不 import 具体实现。"""

from __future__ import annotations

from .base import SearchProvider
from .providers.baidu import BaiduProvider
from .providers.bing_cn import BingCNProvider
from .providers.bocha import BochaProvider
from .providers.doubao import DoubaoProvider
from .providers.tavily import TavilyProvider

SEARCH_PROVIDER_REGISTRY: dict[str, type[SearchProvider]] = {
    "bing_cn": BingCNProvider,
    "baidu": BaiduProvider,
    "bocha": BochaProvider,
    "tavily": TavilyProvider,
    "doubao": DoubaoProvider,
}

__all__ = ["SEARCH_PROVIDER_REGISTRY"]
