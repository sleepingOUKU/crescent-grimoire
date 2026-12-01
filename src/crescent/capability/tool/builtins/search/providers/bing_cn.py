"""Bing CN 搜索 provider — 内置爬虫兜底，无需配置。"""

from __future__ import annotations

import html
import logging
import re

import httpx

from ..base import SearchProvider, SearchProviderMeta, SearchResponse, SearchResult

logger = logging.getLogger(__name__)

_BING_SEARCH_URL = "https://cn.bing.com/search"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


class BingCNProvider(SearchProvider):
    """Bing CN HTML 抓取 provider（内置、无配置字段）。"""

    meta = SearchProviderMeta(
        name="bing_cn",
        display_name="Bing 国内版",
        description="内置爬虫兜底，无需 API Key",
        builtin=True,
        config_fields=[],
    )

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        """Search via Bing CN HTML page."""
        params = {"q": query, "count": str(max_results)}

        async with httpx.AsyncClient(
            timeout=self.get_timeout(), follow_redirects=True
        ) as client:
            response = await client.get(
                _BING_SEARCH_URL,
                params=params,
                headers={"User-Agent": _USER_AGENT},
            )

        if response.status_code != 200:
            raise RuntimeError(f"Bing CN returned HTTP {response.status_code}")

        results = self._parse_results(response.text, max_results)
        return SearchResponse(
            query=query,
            results=results,
            total_count=len(results),
            backend=self.name,
        )

    @staticmethod
    def _parse_results(html_content: str, max_results: int) -> list[SearchResult]:
        """Parse Bing CN search results HTML.

        Result blocks are <li class="b_algo">.
        Title is in <h2><a href="...">...</a></h2>.
        Snippet is in <p class="b_lineclamp..."> or <div class="b_caption"><p>.
        """
        results: list[SearchResult] = []

        # Split by result blocks
        blocks = re.split(r'<li\s+class="b_algo"', html_content)

        for block in blocks[1:]:  # Skip first part before any result
            if len(results) >= max_results:
                break

            # Extract title and URL from <h2><a href="URL">TITLE</a></h2>
            title_match = re.search(
                r'<h2[^>]*>\s*<a\s+[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
                block,
                re.DOTALL,
            )
            if not title_match:
                continue

            url = html.unescape(title_match.group(1))
            title = html.unescape(re.sub(r"<[^>]+>", "", title_match.group(2))).strip()

            if not title:
                continue

            # Extract snippet from <p class="b_lineclamp..."> or <div class="b_caption"><p>
            snippet = ""
            snippet_match = re.search(
                r'<p\s+class="b_lineclamp[^"]*"[^>]*>(.*?)</p>',
                block,
                re.DOTALL,
            )
            if not snippet_match:
                snippet_match = re.search(
                    r'<div\s+class="b_caption"[^>]*>\s*<p[^>]*>(.*?)</p>',
                    block,
                    re.DOTALL,
                )
            if snippet_match:
                snippet = html.unescape(re.sub(r"<[^>]+>", "", snippet_match.group(1))).strip()

            results.append(
                SearchResult(
                    title=title,
                    url=url,
                    snippet=snippet,
                    source="bing_cn",
                )
            )

        return results
