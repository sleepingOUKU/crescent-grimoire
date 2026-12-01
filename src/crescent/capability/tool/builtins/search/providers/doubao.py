"""豆包搜索 provider — 火山引擎豆包搜索（Custom 版 / Global 版）。

认证：HTTP Header `Authorization: Bearer <API_KEY>`。
endpoint 可配置：
- Custom 版（默认）: https://open.feedcoopapi.com/search_api/web_search
- Global 版:        https://open.feedcoopapi.com/search_api/global_search
参考文档: 火山引擎豆包搜索 API（docs/87772/2272953、2548026）。
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..base import ConfigField, SearchProvider, SearchProviderMeta, SearchResponse, SearchResult

logger = logging.getLogger(__name__)

_DEFAULT_ENDPOINT = "https://open.feedcoopapi.com/search_api/web_search"


class DoubaoProvider(SearchProvider):
    """豆包搜索（火山引擎）：endpoint / api_key 均可配置。"""

    meta = SearchProviderMeta(
        name="doubao",
        display_name="豆包搜索",
        description="火山引擎豆包搜索，需要联网搜索控制台的 API Key",
        config_fields=[
            ConfigField(
                key="api_key",
                label="API Key",
                type="password",
                required=True,
                sensitive=True,
            ),
            ConfigField(
                key="endpoint",
                label="Endpoint",
                type="text",
                default=_DEFAULT_ENDPOINT,
            ),
            ConfigField(
                key="search_type",
                label="搜索类型",
                type="select",
                default="web",
                options=["web"],
            ),
        ],
    )

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        """Search via 豆包搜索 API."""
        api_key = self._config.get("api_key", "")
        endpoint = self._config.get("endpoint") or _DEFAULT_ENDPOINT
        search_type = self._config.get("search_type") or "web"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        # 官方 Custom 版字段为大驼峰：Query/SearchType/Count（小写会报 10400 ParamError）
        payload = {
            "Query": query,
            "SearchType": search_type,
            "Count": max_results,
        }

        async with httpx.AsyncClient(timeout=self.get_timeout()) as client:
            response = await client.post(endpoint, headers=headers, json=payload)

        if response.status_code != 200:
            raise RuntimeError(f"豆包搜索 returned HTTP {response.status_code}")

        data = response.json()
        self._raise_if_error(data)

        results = self._parse_results(data, max_results)
        return SearchResponse(
            query=query,
            results=results,
            total_count=len(results),
            backend=self.name,
        )

    @staticmethod
    def _raise_if_error(data: dict[str, Any]) -> None:
        """接口层错误（ResponseMetadata.Error）与业务错误码检查。"""
        error = (data.get("ResponseMetadata") or {}).get("Error")
        if error:
            code = error.get("Code", "")
            message = error.get("Message", "")
            raise RuntimeError(f"豆包搜索接口错误: {code} {message}".strip())

        result = data.get("Result")
        if isinstance(result, dict):
            error_code = result.get("ErrorCode") or result.get("error_code")
            if error_code:
                error_msg = result.get("ErrorMsg") or result.get("error_msg") or ""
                raise RuntimeError(f"豆包搜索业务错误: {error_code} {error_msg}".strip())

    @staticmethod
    def _extract_snippet(raw: Any) -> str:
        """兼容多种 snippet 形态：字符串 / [{Text: ...}] / [str]。"""
        if not raw:
            return ""
        if isinstance(raw, str):
            return raw.strip()
        if isinstance(raw, list):
            parts: list[str] = []
            for item in raw:
                if isinstance(item, dict):
                    text = item.get("Text") or item.get("text") or ""
                else:
                    text = str(item or "")
                if text:
                    parts.append(str(text).strip())
            return " ".join(parts)
        return str(raw)

    @classmethod
    def _parse_results(cls, data: dict[str, Any], max_results: int) -> list[SearchResult]:
        """解析响应：官方结构 Result.WebResults[]，兼容 Global 版 Documents[] 与旧 search_result[]。"""
        result = data.get("Result") or {}
        if not isinstance(result, dict):
            return []

        documents = (
            result.get("WebResults")
            or result.get("Documents")
            or result.get("documents")
            or result.get("search_result")
            or []
        )

        results: list[SearchResult] = []
        for item in documents[:max_results]:
            if not isinstance(item, dict):
                continue
            title = item.get("Title") or item.get("title") or ""
            url = item.get("Url") or item.get("url") or ""
            # Summary（500~1000 字，官方推荐大模型场景）优先，其次 Snippet 短片段，再兼容旧字段形态
            snippet = cls._extract_snippet(
                item.get("Summary") or item.get("Snippet")
                or item.get("summary") or item.get("snippet")
                or item.get("content") or ""
            )

            if title and url:
                results.append(
                    SearchResult(title=title, url=url, snippet=snippet, source="doubao")
                )

        return results
