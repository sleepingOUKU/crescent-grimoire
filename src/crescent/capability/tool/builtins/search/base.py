"""搜索能力层抽象 — provider meta 驱动。

每个搜索源是一个独立的 SearchProvider 实现，自带 SearchProviderMeta：
引擎校验、前端表单渲染均只读 meta，新增 provider 无需改引擎与前端。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar


@dataclass
class SearchResult:
    """Single search result item."""

    title: str
    url: str
    snippet: str = ""
    source: str = ""  # provider 名，如 "tavily" / "doubao" / "bing_cn"


@dataclass
class SearchResponse:
    """Search response from a provider."""

    query: str
    results: list[SearchResult] = field(default_factory=list)
    total_count: int = 0
    backend: str = ""  # 实际产出结果的 provider 名


@dataclass
class ConfigField:
    """provider 声明的单个配置字段（前端表单渲染 + 引擎校验共用）。"""

    key: str
    label: str
    type: str = "text"  # text / password / select / number
    required: bool = False
    default: Any = None
    sensitive: bool = False  # 敏感字段：存储加密、对外脱敏
    options: list[str] | None = None  # select 类型的可选值

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "required": self.required,
            "sensitive": self.sensitive,
        }
        if self.default is not None:
            data["default"] = self.default
        if self.options is not None:
            data["options"] = self.options
        return data


@dataclass
class SearchProviderMeta:
    """provider 元信息：标识 + 所需配置字段声明。"""

    name: str
    display_name: str
    description: str = ""
    builtin: bool = False  # 内置兜底（无需 API Key，默认可用）
    config_fields: list[ConfigField] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "description": self.description,
            "builtin": self.builtin,
            "config_fields": [f.to_dict() for f in self.config_fields],
        }


class SearchProvider(ABC):
    """搜索 provider 抽象基类。

    每个实现自行完成 HTTP 请求与响应解析，互不依赖；
    所需配置字段在自己的 meta.config_fields 中声明。
    """

    meta: ClassVar[SearchProviderMeta]

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self._config = config or {}

    @property
    def name(self) -> str:
        return self.meta.name

    def is_configured(self) -> bool:
        """按 meta.required 校验：任一必填字段缺失即视为不可用。"""
        for f in self.meta.config_fields:
            if not f.required:
                continue
            value = self._config.get(f.key, f.default)
            if not str(value or "").strip():
                return False
        return True

    def get_timeout(self) -> float:
        """超时秒数（search 段全局配置可覆盖，默认 10）。"""
        try:
            return float(self._config.get("timeout", 10) or 10)
        except (TypeError, ValueError):
            return 10.0

    @abstractmethod
    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        """执行一次搜索。

        Args:
            query: 搜索关键词。
            max_results: 最大返回条数。

        Returns:
            SearchResponse。

        Raises:
            Exception: 搜索失败时抛出（引擎据此降级到下一个 provider）。
        """
        ...
