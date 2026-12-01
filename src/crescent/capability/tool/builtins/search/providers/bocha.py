"""Bocha 搜索 provider（https://open.bochaai.com）。"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..base import ConfigField, SearchProvider, SearchProviderMeta, SearchResponse, SearchResult

logger = logging.getLogger(__name__)

_DEFAULT_ENDPOINT = "https://api.bochaai.com/v1/web-search"


class BochaProvider(SearchProvider):
    """Bocha 网页搜索 API。"""

    meta = SearchProviderMeta(
        name="bocha",
        display_name="Bocha 博查",
        description="Bocha 网页搜索 API，需要 API Key",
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
        ],
    )

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        """Search via Bocha API."""
        api_key = self._config.get("api_key", "")
        endpoint = self._config.get("endpoint") or _DEFAULT_ENDPOINT

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "query": query,
            "count": max_results,
            "summary": True,
            "freshness": "noLimit",
        }

        async with httpx.AsyncClient(timeout=self.get_timeout()) as client:
            response = await client.post(endpoint, headers=headers, json=payload)

        if response.status_code != 200:
            raise RuntimeError(f"Bocha API returned HTTP {response.status_code}")

        results = self._parse_results(response.json(), max_results)
        return SearchResponse(
            query=query,
            results=results,
            total_count=len(results),
            backend=self.name,
        )

    @staticmethod
    def _parse_results(data: dict[str, Any], max_results: int) -> list[SearchResult]:
        """Parse Bocha API response (data.webPages.value[])。"""
        results: list[SearchResult] = []
        web_pages = data.get("data", {}).get("webPages", {}).get("value", [])

        for item in web_pages[:max_results]:
            title = item.get("name", "")
            url = item.get("url", "")
            snippet = item.get("snippet", "")

            if title and url:
                results.append(
                    SearchResult(title=title, url=url, snippet=snippet, source="bocha")
                )

        return results
