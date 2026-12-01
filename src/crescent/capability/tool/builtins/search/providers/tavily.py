"""Tavily 搜索 provider（https://tavily.com）。"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..base import ConfigField, SearchProvider, SearchProviderMeta, SearchResponse, SearchResult

logger = logging.getLogger(__name__)

_TAVILY_SEARCH_URL = "https://api.tavily.com/search"


class TavilyProvider(SearchProvider):
    """Tavily Search API（面向 AI Agent 的搜索服务）。"""

    meta = SearchProviderMeta(
        name="tavily",
        display_name="Tavily",
        description="Tavily Search API，面向 AI Agent，需要 API Key",
        config_fields=[
            ConfigField(
                key="api_key",
                label="API Key",
                type="password",
                required=True,
                sensitive=True,
            ),
        ],
    )

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        """Search via Tavily API."""
        api_key = self._config.get("api_key", "")

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
        }

        async with httpx.AsyncClient(timeout=self.get_timeout()) as client:
            response = await client.post(_TAVILY_SEARCH_URL, headers=headers, json=payload)

        if response.status_code != 200:
            raise RuntimeError(f"Tavily API returned HTTP {response.status_code}")

        results = self._parse_results(response.json(), max_results)
        return SearchResponse(
            query=query,
            results=results,
            total_count=len(results),
            backend=self.name,
        )

    @staticmethod
    def _parse_results(data: dict[str, Any], max_results: int) -> list[SearchResult]:
        """Parse Tavily API response (results[].{title,url,content})。"""
        results: list[SearchResult] = []

        for item in data.get("results", [])[:max_results]:
            title = item.get("title", "")
            url = item.get("url", "")
            snippet = item.get("content", "")

            if title and url:
                results.append(
                    SearchResult(title=title, url=url, snippet=snippet, source="tavily")
                )

        return results
