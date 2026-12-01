"""RSS/Atom feed reader — parse a subscription feed by URL.

Uses feedparser for RSS/Atom parsing, httpx for fetching feeds.
定位为「读取 RSS/Atom 订阅源」，内容可以是新闻、博客、播客等任意 feed。
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

_MAX_FEED_SIZE = 512 * 1024  # 512 KB
_TIMEOUT = 20  # seconds

#: full=true 时单条目正文上限。全文模式体积可达摘要模式的 50 倍以上
#: （同源 3 条实测 16432 字符 ≈12880 token），必须截断兜底。
_MAX_ENTRY_CONTENT = 4000

# ── feedparser 可选导入 ──────────────────────────────────────────

try:
    import feedparser

    _HAS_FEEDPARSER = True
except ImportError:
    _HAS_FEEDPARSER = False


def _strip_html(text: str) -> str:
    """去除 HTML 标签。"""
    return re.sub(r"<[^>]+>", "", text).strip()


def _entry_body(entry: dict[str, Any]) -> str:
    """取条目正文（优先 content，回退 summary），去标签后截断。"""
    raw = ""
    contents = entry.get("content") or []
    if contents:
        raw = contents[0].get("value", "")
    if not raw:
        raw = entry.get("summary", "")
    body = _strip_html(raw)
    if len(body) > _MAX_ENTRY_CONTENT:
        body = body[:_MAX_ENTRY_CONTENT] + f"…（已截断，原文 {len(body)} 字符）"
    return body


# ═══════════════════════════════════════════════════════════════════
# RssReaderTool
# ═══════════════════════════════════════════════════════════════════


class RssReaderTool(BaseTool):
    """RSS/Atom 订阅源读取 — 按 URL 抓取并结构化返回条目。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="rss_reader",
            capability_tags=["network"],
            description="读取 RSS/Atom 订阅源：给定 feed URL，返回条目标题、链接、发布时间与摘要。",
            category="web",
            keywords=[
                "rss",
                "atom",
                "feed",
                "订阅源",
                "订阅",
                "博客",
                "博客更新",
                "播客",
            ],
            param_schema={
                "type": "object",
                "properties": {
                    "feed_url": {
                        "type": "string",
                        "description": "RSS/Atom 订阅源 URL",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最大返回条目数",
                        "default": 10,
                    },
                    "full": {
                        "type": "boolean",
                        "description": "是否返回条目正文全文（默认只返回摘要，正文体积可达数十倍）",
                        "default": False,
                    },
                },
                "required": ["feed_url"],
            },
            is_core=False,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        if not _HAS_FEEDPARSER:
            return ToolCallResult(
                success=False,
                error="feedparser is not installed. Run: pip install feedparser",
            )

        feed_url = str(params.get("feed_url") or "").strip()
        if not feed_url:
            return ToolCallResult(success=False, error="feed_url is required")

        limit = params.get("limit", 10)
        full = bool(params.get("full", False))

        try:
            return await self._read(feed_url, limit, full)
        except Exception as e:
            logger.error("RssReader failed for %s: %s", feed_url, e)
            return ToolCallResult(success=False, error=f"fetch feed failed: {e}")

    @staticmethod
    async def _read(feed_url: str, limit: int, full: bool) -> ToolCallResult:
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True) as client:
            response = await client.get(feed_url, headers={"User-Agent": "CrescentBot/1.0"})

        if response.status_code != 200:
            return ToolCallResult(
                success=False,
                error=f"Feed returned status {response.status_code}",
            )

        feed = feedparser.parse(response.text[:_MAX_FEED_SIZE])

        if feed.bozo and not feed.entries:
            return ToolCallResult(
                success=False,
                error=f"Failed to parse feed: {feed.bozo_exception}",
            )

        title = feed.feed.get("title", feed_url)
        entries = feed.entries[:limit]

        if not entries:
            return ToolCallResult(success=True, result=f"Feed '{title}' has no entries")

        lines = [f"Feed: {title} ({len(feed.entries)} entries, showing {len(entries)}):\n"]
        for i, entry in enumerate(entries, 1):
            entry_title = entry.get("title", "(no title)")
            link = entry.get("link", "")
            published = entry.get("published", "")
            body = _entry_body(entry) if full else _strip_html(entry.get("summary", ""))[:120]

            lines.append(f"{i}. {entry_title}")
            if published:
                lines.append(f"   Published: {published}")
            if link:
                lines.append(f"   Link: {link}")
            if body:
                lines.append(f"   {body}")
            lines.append("")

        return ToolCallResult(success=True, result="\n".join(lines))
