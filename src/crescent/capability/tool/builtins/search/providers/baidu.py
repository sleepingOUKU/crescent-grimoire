"""百度搜索 provider — 内置爬虫兜底，优化中文内容，无需配置。"""

from __future__ import annotations

import html
import logging
import re

import httpx

from ..base import SearchProvider, SearchProviderMeta, SearchResponse, SearchResult

logger = logging.getLogger(__name__)

_BAIDU_SEARCH_URL = "https://www.baidu.com/s"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


class BaiduProvider(SearchProvider):
    """百度搜索 provider（内置、无配置字段）。"""

    meta = SearchProviderMeta(
        name="baidu",
        display_name="百度",
        description="内置爬虫兜底，无需 API Key，适合中文内容",
        builtin=True,
        config_fields=[],
    )

    async def search(self, query: str, max_results: int = 5) -> SearchResponse:
        """Search via Baidu."""
        params = {"wd": query, "rn": str(max_results)}

        async with httpx.AsyncClient(
            timeout=self.get_timeout(), follow_redirects=True
        ) as client:
            response = await client.get(
                _BAIDU_SEARCH_URL,
                params=params,
                headers={
                    "User-Agent": _USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Cookie": "BAIDUID=RANDOMID:FG=1;",  # Minimal cookie to avoid redirect
                },
            )

        if response.status_code != 200:
            raise RuntimeError(f"Baidu returned HTTP {response.status_code}")

        results = self._parse_results(response.text, max_results)
        return SearchResponse(
            query=query,
            results=results,
            total_count=len(results),
            backend=self.name,
        )

    @staticmethod
    def _parse_results(html_content: str, max_results: int) -> list[SearchResult]:
        """Parse Baidu search results HTML.

        Result blocks are <div class="result c-container ..."> or <div class="c-container">.
        Title is in <h3 class="t/c-title ..."><a href="...">...</a></h3>.
        Snippet is in <div class="c-abstract"> or <span class="content-right_...">.
        """
        results: list[SearchResult] = []

        # Split by result containers
        # Baidu uses various class patterns: "result c-container", "c-container", "result"
        blocks = re.split(
            r'<div\s+class="(?:result\s+)?c-container[^"]*"',
            html_content,
        )

        for block in blocks[1:]:  # Skip first part before any result
            if len(results) >= max_results:
                break

            # Extract title and URL from <h3><a href="URL">TITLE</a></h3>
            title_match = re.search(
                r'<h3[^>]*>\s*<a\s+[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
                block,
                re.DOTALL,
            )
            if not title_match:
                continue

            url = html.unescape(title_match.group(1))
            title = html.unescape(re.sub(r"<[^>]+>", "", title_match.group(2))).strip()

            if not title:
                continue

            # Baidu uses redirect URLs (www.baidu.com/link?url=...)
            # Keep them as-is; they will redirect when accessed

            # Extract snippet
            snippet = ""
            # Try multiple snippet patterns
            snippet_patterns = [
                r'<div\s+class="c-abstract[^"]*"[^>]*>(.*?)</div>',
                r'<span\s+class="content-right_[^"]*"[^>]*>(.*?)</span>',
                r'<div\s+class="c-span-last[^"]*"[^>]*>(.*?)</div>',
            ]
            for pattern in snippet_patterns:
                snippet_match = re.search(pattern, block, re.DOTALL)
                if snippet_match:
                    snippet = html.unescape(re.sub(r"<[^>]+>", "", snippet_match.group(1))).strip()
                    break

            results.append(
                SearchResult(
                    title=title,
                    url=url,
                    snippet=snippet,
                    source="baidu",
                )
            )

        return results
