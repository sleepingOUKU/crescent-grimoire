"""Web tools — HTTP request, web fetch, web search, weather query.

All web tools are async (use httpx for network I/O).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.builtins.search import SearchEngine
from crescent.models.stop_signal import StopSignalCode
from crescent.models.tool import ToolCallResult, ToolMeta

logger = logging.getLogger(__name__)

_MAX_RESPONSE_SIZE = 8 * 1024  # 8 KB
_MAX_TIMEOUT = 30  # seconds

# ── L4: 提取质量守卫 ──
# readability 在短内容页面常误选版权页脚为“正文”，需质量评估 + 全量回退
_MIN_CONTENT_LEN = 200  # 提取正文低于此长度视为“过少”
_BOILERPLATE_KEYWORDS = (
    "版权所有",
    "copyright",
    "all rights reserved",
    "备案号",
    "icp备",
    "未经书面授权",
    "免责声明",
)

# ── L5: 长页面智能提取 ──
_FETCH_CACHE_MAX_TASKS = 30  # 抓取内容缓存的任务数上限（offset 分段读取用）

# Try to import readability and html2text
try:
    from readability import Document as ReadabilityDocument

    _HAS_READABILITY = True
except ImportError:
    _HAS_READABILITY = False
    # 缺依赖 = 抓取质量降级（pyproject 已声明该依赖，缺失说明安装不完整）
    logger.warning(
        "readability-lxml 未安装：网页正文提取降级为粗略回退。请执行 uv sync 补装依赖"
    )

try:
    import html2text as _html2text_module

    _HAS_HTML2TEXT = True
except ImportError:
    _HAS_HTML2TEXT = False
    logger.warning(
        "html2text 未安装：HTML → Markdown 转换被禁用。请执行 uv sync 补装依赖"
    )

# ── 安全过滤 ─────────────────────────────────────────────────────

_BLOCKED_SCHEMES = {"file", "ftp", "gopher"}
_BLOCKED_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254"}


def _validate_url(url: str) -> str | None:
    """验证 URL 安全性，返回错误信息或 None（通过验证）。"""
    try:
        parsed = urlparse(url)
    except Exception:
        return f"Invalid URL: {url}"

    if parsed.scheme not in ("http", "https"):
        return f"Blocked scheme '{parsed.scheme}', only http/https allowed"

    hostname = parsed.hostname or ""
    if hostname.lower() in _BLOCKED_HOSTS:
        return f"Blocked host: {hostname}"

    # 阻止内网 IP（简单检查）
    if hostname.startswith(
        (
            "10.",
            "172.16.",
            "172.17.",
            "172.18.",
            "172.19.",
            "172.20.",
            "172.21.",
            "172.22.",
            "172.23.",
            "172.24.",
            "172.25.",
            "172.26.",
            "172.27.",
            "172.28.",
            "172.29.",
            "172.30.",
            "172.31.",
            "192.168.",
        )
    ):
        return f"Blocked private IP: {hostname}"

    return None


# ── HTML 正文提取 ────────────────────────────────────────────────


class _TextExtractor(HTMLParser):
    """从 HTML 中提取可见文本，去除 script/style/nav 等噪声。"""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "head", "nav", "footer", "header"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag.lower() in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self._parts.append(text)

    def get_text(self) -> str:
        return "\n".join(self._parts)


def _extract_text(html: str) -> str:
    """从 HTML 提取纯文本。"""
    parser = _TextExtractor()
    parser.feed(html)
    return parser.get_text()


def _extract_with_readability(html_content: str) -> tuple[str, str]:
    """使用 readability 提取正文内容。

    Returns:
        Tuple of (title, clean_html).
        If readability fails, returns ("", original_html).
    """
    if not _HAS_READABILITY:
        return ("", html_content)

    try:
        doc = ReadabilityDocument(html_content)
        return (doc.title() or "", doc.summary() or html_content)
    except Exception as e:
        logger.debug("readability extraction failed: %s", e)
        return ("", html_content)


def _html_to_markdown(html_content: str) -> str:
    """将 HTML 转换为 Markdown 格式。

    Uses html2text if available, otherwise falls back to text extraction.
    """
    if _HAS_HTML2TEXT:
        try:
            h = _html2text_module.HTML2Text()
            h.ignore_links = False
            h.ignore_images = True
            h.ignore_emphasis = False
            h.body_width = 0  # No line wrapping
            return h.handle(html_content)
        except Exception as e:
            logger.debug("html2text conversion failed: %s", e)

    # Fallback to plain text
    return _extract_text(html_content)


def _extract_inline_json(html_content: str) -> dict | None:
    """尝试从 SPA 页面提取内联 JSON 数据。

    Checks for __NEXT_DATA__, __NUXT__, and similar patterns.
    """
    patterns = [
        # Next.js
        r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        # Nuxt.js
        r"window\.__NUXT__\s*=\s*(\{.*?\});?\s*</script>",
        # Generic window.__DATA__
        r"window\.__[A-Z_]+__\s*=\s*(\{.*?\});?\s*</script>",
    ]

    for pattern in patterns:
        match = re.search(pattern, html_content, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group(1))
                return data
            except json.JSONDecodeError:
                continue

    return None


def _detect_spa_page(html: str) -> bool:
    """检测 HTML 是否为单页应用（客户端渲染）。

    检测信号：
    - <script> 标签数量和体积过大
    - <link rel="stylesheet"> 包含 JS bundle 特征
    - 有大量内联 JavaScript 代码
    - HTML 结构非常简单但包含多个 data-* 属性
    - React/Vue/Angular 容器标识
    """
    html_lower = html.lower()

    # 统计各类型标签
    script_count = html_lower.count("<script")
    html_lower.count("<link")
    data_attr_count = html_lower.count("data-")

    # 计算 script 总长度占 HTML 的比例（包括 src 属性引用的脚本）
    # 使用更宽松的正则：匹配 <script...>...</script> 或 <script.../>
    script_tags = re.findall(r"<script[^>]*>(.*?)</script>|<script[^>]*/>", html, re.DOTALL)
    total_script_len = sum(len(tag) for tag in script_tags)
    html_len = len(html)

    # SPA 检测启发式规则
    signals = 0

    # 信号 1: script 标签超过 3 个（即使是外部引用也是大型应用）
    if script_count >= 3:
        signals += 2
    elif script_count == 1 and total_script_len < 50:
        # 单个小型内联脚本（如 analytics）不视为 SPA
        pass

    # 信号 2: 内联 script 代码超过 HTML 的 5%（仅对大页面有效）
    if html_len > 500:  # 只对小页面以下的检测有效
        if (total_script_len / html_len) > 0.05:
            signals += 2

    # 信号 3: 有多个 data-* 属性（React/Vue 常见）
    if data_attr_count >= 5:
        signals += 1

    # 信号 4: link 标签包含 CSS bundles (Mintlify/Next.js 特征)
    if any("chunks" in href for href in re.findall(r'href=["\']([^"\']+)["\']', html)):
        signals += 2

    # 信号 5: React/Vue/Angular 根容器标识
    react_indicators = ["__next__", "root", "__app", "app-root"]
    if any(indicator in html_lower for indicator in react_indicators):
        signals += 1

    # 信号 6: Mintlify 特定特征
    if "mintlify" in html_lower or "mintcdn" in html_lower:
        signals += 2

    # 防止误判：只有当有多个强信号时才判定为 SPA
    # 单个 script 标签 + root 容器不足以判断
    weak_signals = (data_attr_count >= 5) + ("__next__" in html_lower or "root" in html_lower)
    if (
        weak_signals >= 2
        and script_count < 3
        and not any(kw in html_lower for kw in ["mintlify", "mintcdn", "chunks", "__next_data__"])
    ):
        return False

    return signals >= 2


def _extract_links(html: str) -> list[str]:
    """从 HTML 提取所有链接。"""
    links: list[str] = []
    pattern = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)
    for match in pattern.finditer(html):
        links.append(match.group(1))
    return links


# ── L4: 提取质量守卫 ─────────────────────────────


def _is_boilerplate_content(text: str) -> bool:
    """检测提取内容是否主要为页面样板（版权/页脚/导航等）而非真实正文。

    短内容页面常见：readability 误将版权页脚当正文（如仅提取到
    “XX网版权所有...All Rights Reserved”）。触发条件：文本过短且含样板关键词。
    """
    stripped = text.strip()
    if len(stripped) >= _MIN_CONTENT_LEN:
        return False
    lowered = stripped.lower()
    return any(kw in lowered for kw in _BOILERPLATE_KEYWORDS)


def _extract_best_content(html_content: str) -> tuple[str, str]:
    """带质量守卫的正文提取（L4）。

    优先 readability 智能提取；当其结果过短或为页面样板（版权/页脚，
    短内容页面常见误判）时，回退全量提取并取较优者。

    Returns:
        (title, text)
    """
    title, clean_html = _extract_with_readability(html_content)
    readability_text = ""
    if clean_html and len(clean_html) > 100:
        readability_text = _html_to_markdown(clean_html)
        if title:
            readability_text = f"# {title}\n\n{readability_text}"

    rt = readability_text.strip()
    # readability 结果健康 → 直接使用
    if rt and len(rt) >= _MIN_CONTENT_LEN and not _is_boilerplate_content(readability_text):
        return title, readability_text

    # readability 结果低质量 → 与全量提取取较优者
    full_text = _extract_text(html_content)
    if len(full_text.strip()) > len(rt):
        logger.info(
            "[web_fetch] readability 低质量结果(%d字符)，回退全量提取(%d字符)",
            len(rt),
            len(full_text.strip()),
        )
        return title, full_text
    return title, readability_text


# ── L5: 长页面智能提取 ───────────────────────────


def _extract_focused(text: str, focus: str) -> str:
    """按关注关键词提取命中的段落（长页面相关内容提取）。

    将 focus 按空白切分为多个关键词，选取命中任一关键词的段落
    （大小写不敏感子串匹配）。无命中时返回空串，由调用方回退默认提取。
    """
    keywords = [k.strip().lower() for k in focus.split() if k.strip()]
    if not keywords:
        return ""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) <= 1:  # 无空行分段 → 按行切分
        paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
    matched = [p for p in paragraphs if any(kw in p.lower() for kw in keywords)]
    return "\n\n".join(matched)


def _smart_truncate(text: str, max_size: int) -> str:
    """智能截断：保留头部(60%) + 尾部(40%)，中间插入提示。

    新闻/文章正文常位于页面靠后位置，仅截头部易切断正文；
    头尾截断同时保留开头语境与结尾正文。
    """
    if len(text) <= max_size:
        return text
    head_size = int(max_size * 0.6)
    tail_size = max_size - head_size
    remaining = len(text) - max_size
    return (
        f"{text[:head_size]}\n\n"
        f"[...中间省略约 {remaining // 1000}K 字符，"
        f"可用 extract_mode='summary' 获取摘要，或传 focus='关键词' 提取相关内容...]\n\n"
        f"{text[-tail_size:]}"
    )


# 任务级抓取内容缓存（offset 分段读取用，有界防泄漏）
_fetch_content_cache: dict[str, dict[str, str]] = {}  # task_id -> {url: 完整文本}


def _cache_fetch_content(task_id: str, url: str, text: str) -> None:
    """缓存任务抓取到的完整文本，供 offset 分段读取复用。"""
    if not task_id:
        return
    if len(_fetch_content_cache) > _FETCH_CACHE_MAX_TASKS:
        for old_key in list(_fetch_content_cache.keys())[:10]:
            del _fetch_content_cache[old_key]
    _fetch_content_cache.setdefault(task_id, {})[url] = text


def _get_cached_content(task_id: str, url: str) -> str | None:
    """读取任务缓存的完整文本（未命中返回 None）。"""
    if not task_id:
        return None
    return _fetch_content_cache.get(task_id, {}).get(url)


# ═══════════════════════════════════════════════════════════════════
# HttpRequestTool
# ═══════════════════════════════════════════════════════════════════


class HttpRequestTool(BaseTool):
    """发送 HTTP 请求（GET/POST/PUT/DELETE）。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="http_request",
            capability_tags=["network"],
            description="发送 HTTP 请求到指定 URL。支持 GET/POST/PUT/DELETE 方法。",
            category="web",
            keywords=["http", "request", "api", "url", "请求", "接口", "调用"],
            param_schema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "请求 URL（http/https）"},
                    "method": {
                        "type": "string",
                        "description": "HTTP 方法",
                        "enum": ["GET", "POST", "PUT", "DELETE"],
                        "default": "GET",
                    },
                    "headers": {
                        "type": "object",
                        "description": "请求头（键值对）",
                        "additionalProperties": {"type": "string"},
                    },
                    "body": {"type": "string", "description": "请求体（JSON 字符串）"},
                    "timeout": {
                        "type": "integer",
                        "description": "超时秒数，最大 30",
                        "default": 15,
                    },
                },
                "required": ["url"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        url = params["url"]
        error = _validate_url(url)
        if error:
            return ToolCallResult(success=False, error=error)

        method = params.get("method", "GET").upper()
        headers = params.get("headers", {})
        body = params.get("body")
        timeout = min(params.get("timeout", 15), _MAX_TIMEOUT)

        try:
            response = await self._send_request(url, method, headers, body, timeout)
        except httpx.ReadTimeout:
            return self._read_timeout_error(url, timeout)
        except httpx.ConnectTimeout:
            return self._connect_timeout_error(url)
        except httpx.HTTPStatusError as e:
            return self._status_error(e, url)
        except httpx.RequestError as e:
            return self._request_error(e, url)

        return ToolCallResult(success=True, result=self._render_response(response))

    @staticmethod
    async def _send_request(
        url: str, method: str, headers: dict[str, Any], body: Any, timeout: int
    ) -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await client.request(
                method=method,
                url=url,
                headers=headers if headers else None,
                content=body if body else None,
            )

    @staticmethod
    def _render_response(response: httpx.Response) -> str:
        """解析响应并渲染结果：JSON 美化 → 智能截断 → 状态码头部。"""
        # 先获取响应内容
        response_text = response.text

        # 检测是否为 SPA/客户端渲染页面
        is_spa = _detect_spa_page(response_text)

        # 解析响应
        content_type = response.headers.get("content-type", "")
        result_text = HttpRequestTool._decode_response_body(
            response, response_text, content_type
        )

        # 智能截断：区分不同类型内容的处理策略
        result_text = HttpRequestTool._apply_truncation(result_text, content_type, is_spa)

        return (
            f"HTTP 请求成功:\n"
            f"  状态码: {response.status_code}\n"
            f"  Content-Type: {content_type}\n"
            f"---\n{result_text}"
        )

    @staticmethod
    def _decode_response_body(
        response: httpx.Response, response_text: str, content_type: str
    ) -> str:
        """JSON 响应美化输出（解析失败时回退原文），其余原样返回。"""
        if "json" not in content_type:
            return response_text
        try:
            parsed = response.json()
            import json

            return json.dumps(parsed, ensure_ascii=False, indent=2)
        except Exception:
            return response_text

    @staticmethod
    def _apply_truncation(result_text: str, content_type: str, is_spa: bool) -> str:
        """智能截断：区分 HTML/SPA 与普通内容，附加不同的续读建议。"""
        if len(result_text) <= _MAX_RESPONSE_SIZE:
            return result_text
        truncated_content = result_text[:_MAX_RESPONSE_SIZE]
        remaining_bytes = len(result_text.encode("utf-8")) - _MAX_RESPONSE_SIZE

        # HTML 页面特殊处理
        if content_type.startswith("text/html") or not is_spa:
            truncation_marker = (
                f"\n\n[CONTENT TRUNCATED: 已截断至 {_MAX_RESPONSE_SIZE} 字符，"
                f"剩余约 {remaining_bytes // 1024} KB 未显示]\n"
                f"建议: 如需获取更多内容，可以尝试:\n"
                f"  1. 使用 web_fetch 工具（更健壮的网页正文提取）\n"
                f"  2. 指定 extract_mode='summary' 获取摘要\n"
                f"  3. 查看特定段落或使用搜索工具"
            )
        else:
            # SPA 页面提示
            truncation_marker = (
                "\n\n[CONTENT TRUNCATED + SPA DETECTED]\n"
                "⚠️ 检测到这是一个客户端渲染的单页应用（SPA），初始 HTML 主要包含脚本和样式。\n"  # noqa: E501
                "实际文档内容通过 JavaScript 动态加载，无法通过 HTTP 请求直接获取。\n\n"
                "推荐方案:\n"
                "  1. 使用 web_search 搜索该页面的主题内容\n"
                "  2. 让用户复制粘贴需要的文本内容\n"
                "  3. 尝试访问该站点的 API 端点（如果有）\n"
                "  4. 查看页面源码中的 JSON data 注入点"
            )
        return truncated_content + truncation_marker

    @staticmethod
    def _read_timeout_error(url: str, timeout: int) -> ToolCallResult:
        logger.warning("Read timeout: %s (%ds)", url, timeout)
        return ToolCallResult(
            success=False,
            error=(
                f"Read timeout after {timeout}s\n"
                f"URL: {url}\n"
                f"可能原因: 服务器响应慢或数据量过大\n"
                f"建议:\n"
                f"  1. 稍后重试\n"
                f"  2. 检查 URL 是否可访问\n"
                f"  3. 使用 web_fetch 替代（更健壮的网页抓取）"
            ),
        )

    @staticmethod
    def _connect_timeout_error(url: str) -> ToolCallResult:
        logger.warning("Connect timeout: %s", url)
        return ToolCallResult(
            success=False,
            error=(
                f"连接超时: {url}\n"
                f"可能原因: 目标服务器无响应或网络不通\n"
                f"建议:\n"
                f"  1. 检查 URL 是否正确\n"
                f"  2. 稍后重试或使用备用源\n"
                f"  3. 使用 ping 验证网络连通性"
            ),
        )

    @staticmethod
    def _status_error(e: httpx.HTTPStatusError, url: str) -> ToolCallResult:
        status = e.response.status_code
        reason = e.response.reason_phrase
        headers_str = "; ".join(f"{k}: {v}" for k, v in e.response.headers.items())[:200]

        # 根据状态码分类提供建议
        suggestion_map = {
            400: "请求格式错误，请检查 URL 参数和请求头",
            401: "需要认证，请检查 API Key 或登录状态",
            403: "禁止访问，可能是权限不足或 IP 被封锁",
            404: "资源不存在，请检查 URL 路径是否正确",
            405: "方法不允许，请检查 HTTP method (GET/POST)",
            429: "请求频率过高，请稍后重试或增加间隔",
            500: "服务器内部错误，请稍后重试",
            502: "网关错误，目标服务器返回无效响应",
            503: "服务暂时不可用，可能正在维护中",
            504: "网关超时，上游服务器响应超时",
        }
        suggestion = suggestion_map.get(status, f"HTTP {status} 错误，详情见上方")

        logger.warning("HTTP error %d: %s for %s", status, reason, url)
        return ToolCallResult(
            success=False,
            error=(
                f"HTTP 错误 {status}: {reason}\n"
                f"URL: {url}\n"
                f"响应头: {headers_str}\n\n"
                f"常见原因:\n"
                f"  - 4xx: 客户端错误（请检查请求格式、认证、权限）\n"
                f"  - 5xx: 服务端错误（请稍后重试或联系服务商）\n\n"
                f"建议: {suggestion}"
            ),
        )

    @staticmethod
    def _request_error(e: httpx.RequestError, url: str) -> ToolCallResult:
        error_type = type(e).__name__
        logger.error("Request failed: %s for %s: %s", error_type, url, e)

        # 细化网络错误类型
        if "DNS resolution" in str(e) or "Name or service not known" in str(e):
            detail = "域名解析失败，请检查 URL 的域名是否正确"
        elif "Connection refused" in str(e):
            detail = "连接被拒绝，目标服务器可能未启动或端口错误"
        elif "Network is unreachable" in str(e):
            detail = "网络不可达，请检查网络连接"
        else:
            detail = str(e)[:200]

        return ToolCallResult(
            success=False,
            error=(
                f"网络错误 ({error_type}): {url}\n"
                f"详细: {detail}\n\n"
                f"排查步骤:\n"
                f"  1. 确认 URL 格式正确（http:// 或 https://）\n"
                f"  2. 使用 curl 手动测试: curl -I {url}\n"
                f"  3. 检查防火墙和网络代理设置"
            ),
        )


# ═══════════════════════════════════════════════════════════════════
# WebFetchTool
# ═══════════════════════════════════════════════════════════════════


class WebFetchTool(BaseTool):
    """抓取网页内容并提取正文。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="web_fetch",
            capability_tags=["network"],
            description=(
                "抓取网页内容，智能提取正文。支持 Markdown 格式、全文、摘要和链接提取。"
                "长页面可传 focus 关键词提取相关内容，或传 offset 分段续读。"
            ),
            category="web",
            keywords=["fetch", "web", "page", "抓取", "网页", "链接", "阅读"],
            param_schema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "网页 URL"},
                    "extract_mode": {
                        "type": "string",
                        "description": "提取模式: markdown(智能正文转MD), full(全文), summary(摘要), links(链接)",  # noqa: E501
                        "enum": ["markdown", "full", "summary", "links"],
                        "default": "markdown",
                    },
                    "focus": {
                        "type": "string",
                        "description": "可选，关注关键词（空格分隔多个）。提供后优先提取含关键词的段落，适合从长页面提取相关内容",  # noqa: E501
                    },
                    "offset": {
                        "type": "integer",
                        "description": "可选，内容起始偏移量（字符数）。用于长页面分段续读，0 或省略表示从头开始",  # noqa: E501
                        "default": 0,
                    },
                },
                "required": ["url"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        url = params["url"]
        error = _validate_url(url)
        if error:
            return ToolCallResult(success=False, error=error)

        mode = params.get("extract_mode", "markdown")
        focus = (params.get("focus") or "").strip()
        offset = int(params.get("offset") or 0)
        task_id = ctx.extras.get("task_id", "")

        try:
            # ── L5: offset 分段续读 ── 命中缓存则直接切片，避免重复抓取（也避免触发循环防护）
            if offset > 0:
                cached = _get_cached_content(task_id, url)
                if cached is not None:
                    return self._slice_content(url, cached, offset)

            async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
                response = await client.get(url, headers={"User-Agent": "CrescentBot/1.0"})

            if response.status_code != 200:
                return ToolCallResult(
                    success=False,
                    error=f"HTTP {response.status_code} for {url}",
                )

            html_content = response.text

            if mode == "links":
                links = _extract_links(html_content)[:30]
                result = f"Links found in {url}:\n" + "\n".join(links)
                return ToolCallResult(success=True, result=result)

            # ── 正文提取 ── markdown 走 L4 质量守卫，full/summary 走全量提取
            if mode == "markdown":
                _title, text = _extract_best_content(html_content)
            else:
                text = _extract_text(html_content)

            # 空内容 → SPA / 内联 JSON 检测
            if not text.strip():
                inline_data = _extract_inline_json(html_content)
                if inline_data:
                    text = f"[SPA 内联数据]\n{json.dumps(inline_data, ensure_ascii=False, indent=2)[:_MAX_RESPONSE_SIZE]}"  # noqa: E501
                elif _detect_spa_page(html_content):
                    return ToolCallResult(
                        success=True,
                        error=(
                            "页面为单页应用（SPA），客户端渲染，HTML 中无实际内容。\n"
                            "建议:\n"
                            "  1. 使用 web_search 搜索该主题\n"
                            "  2. 请用户复制粘贴所需内容"
                        ),
                    )
                else:
                    return ToolCallResult(success=True, result=f"页面 {url} 无可提取内容")

            # ── L4: 低内容信号 ── 提取后仍过少 → 明确告知 LLM 换策略，避免反复抓取同类页面
            if len(text.strip()) < _MIN_CONTENT_LEN:
                return ToolCallResult(
                    success=True,
                    result=(
                        f"内容来自 {url}:\n\n{text.strip()}\n\n"
                        f"[注意] 该页面可提取内容过少（{len(text.strip())} 字符），"
                        "可能为 JS 动态渲染或提取失败。\n"
                        "不要继续抓取同类页面，请改用 web_search 搜索相关信息。"
                    ),
                )

            # ── L5: focus 关键词提取（优先于 summary）──
            if focus:
                focused = _extract_focused(text, focus)
                if focused:
                    text = f"[与 '{focus}' 相关的内容]\n\n{focused}"
                # 无命中 → 保留原文走下方截断流程
            elif mode == "summary":
                paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
                text = "\n\n".join(paragraphs[:5])
                if len(paragraphs) > 5:
                    text += f"\n\n... (共 {len(paragraphs)} 段，显示前 5 段)"

            # 缓存完整文本（供 offset 分段续读）
            _cache_fetch_content(task_id, url, text)

            # ── L5: offset 指定但首次抓取未命中缓存 → 从完整文本切片 ──
            if offset > 0:
                return self._slice_content(url, text, offset)

            # ── L5: 智能截断（头 + 尾）──
            text = _smart_truncate(text, _MAX_RESPONSE_SIZE)

            return ToolCallResult(success=True, result=f"内容来自 {url}:\n\n{text}")

        except httpx.TimeoutException:
            return ToolCallResult(success=False, error=f"抓取超时: {url}")
        except httpx.RequestError as e:
            return ToolCallResult(success=False, error=f"抓取失败: {e}")

    @staticmethod
    def _slice_content(url: str, full_text: str, offset: int) -> ToolCallResult:
        """按 offset 分段读取长内容（L5）。"""
        chunk = full_text[offset : offset + _MAX_RESPONSE_SIZE]
        if not chunk:
            return ToolCallResult(
                success=True,
                result=(
                    f"已到达 {url} 内容末尾（共 {len(full_text)} 字符）。请基于已读内容组织回复。"
                ),
            )
        next_offset = offset + len(chunk)
        has_more = next_offset < len(full_text)
        hint = f"\n\n[分段读取] 当前第 {offset}-{next_offset} 字符，共 {len(full_text)} 字符。" + (
            f"可传 offset={next_offset} 继续读取。" if has_more else "已全部读完。"
        )
        return ToolCallResult(
            success=True, result=f"内容来自 {url} (offset={offset}):\n\n{chunk}{hint}"
        )


# ═══════════════════════════════════════════════════════════════════
# WebSearchTool — 多后端搜索引擎
# ═══════════════════════════════════════════════════════════════════

# ── 任务级搜索结果 URL 去重缓存（参考 FreeAskInternet 三级去重策略）──
_URL_HISTORY_MAX_TASKS = 30  # 缓存最多保留的任务数
_search_url_history: dict[str, set[str]] = {}  # task_id → 已返回 URL 集合

#: 搜索结果数默认值（与 SearchEngine.search 的默认值一致）
_DEFAULT_SEARCH_RESULTS = 5


def _get_seen_urls(task_id: str) -> set[str]:
    """获取任务已返回过的 URL 集合（有界缓存，防止内存泄漏）。"""
    if len(_search_url_history) > _URL_HISTORY_MAX_TASKS:
        # 淘汰最早的任务记录（dict 保持插入顺序）
        for old_key in list(_search_url_history.keys())[:10]:
            del _search_url_history[old_key]
    return _search_url_history.setdefault(task_id, set())


class WebSearchTool(BaseTool):
    """在互联网上搜索信息，支持多搜索后端自动切换。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="web_search",
            capability_tags=["network"],
            description="在互联网上搜索信息，支持 Bing、百度等多后端，自动 fallback。",
            category="web",
            keywords=["search", "web", "搜索", "查找", "google", "互联网", "baidu", "bing"],
            param_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "max_results": {
                        "type": "integer",
                        "description": "最大返回结果数",
                        "default": _DEFAULT_SEARCH_RESULTS,
                    },
                },
                "required": ["query"],
            },
            is_core=True,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        query = params.get("query", "")
        max_results = params.get("max_results", _DEFAULT_SEARCH_RESULTS)

        if not query.strip():
            return ToolCallResult(success=False, error="搜索关键词不能为空")

        # Get search config from global config
        config_manager = ctx.extras.get("config_manager")
        search_config = {}
        if config_manager:
            search_config = config_manager.get("search", {}) or {}

        try:
            engine = SearchEngine(search_config)
            response = await engine.search(query, max_results)

            if not response.results:
                return ToolCallResult(
                    success=True,
                    result=f"未找到相关结果: {query}",
                )

            # ── URL 去重：过滤同一任务内已返回过的结果 ──
            task_id = ctx.extras.get("task_id", "")
            seen_urls = _get_seen_urls(task_id) if task_id else set()
            new_results = [r for r in response.results if r.url not in seen_urls]
            dup_count = len(response.results) - len(new_results)
            if task_id:
                seen_urls.update(r.url for r in response.results)

            # 全部重复：返回明确的停止信号（配合 TaskAgent 循环检测快速路径）
            if not new_results:
                return ToolCallResult(
                    success=True,
                    result=(
                        f"搜索结果: {query} (来自 {response.backend})\n"
                        f"[注意] 全部 {dup_count} 条结果与之前的搜索重复，无新增有效信息。"
                        "请基于已有信息组织回复，不要继续重复搜索。"
                    ),
                    stop_signal=StopSignalCode.NO_NEW_INFO,
                )

            # ── 质量校验：过滤低质量结果（snippet 过短或无标题）──
            quality_results = []
            low_quality_count = 0
            for r in new_results:
                # 跳过无标题或 snippet 过短的结果（可能是广告或无效链接）
                if not r.title or len(r.title.strip()) < 3:
                    low_quality_count += 1
                    continue
                if r.snippet and len(r.snippet.strip()) < 20:
                    low_quality_count += 1
                    continue
                quality_results.append(r)

            # 质量过滤后无结果，回退使用原始结果（但标注质量警告）
            if not quality_results and new_results:
                quality_results = new_results
                low_quality_count = 0

            lines = [f"搜索结果: {query} (来自 {response.backend})\n"]
            for i, r in enumerate(quality_results, 1):
                lines.append(f"{i}. {r.title}")
                lines.append(f"   URL: {r.url}")
                if r.snippet:
                    lines.append(f"   {r.snippet}")
                # 来源归因：标注搜索来源
                if r.source:
                    lines.append(f"   [来源: {r.source}]")
                lines.append("")

            if dup_count > 0:
                lines.append(f"[注意] 已过滤 {dup_count} 条与之前搜索重复的结果")
            if low_quality_count > 0:
                lines.append(f"[质量提示] 已过滤 {low_quality_count} 条低质量结果")

            return ToolCallResult(success=True, result="\n".join(lines))

        except RuntimeError as e:
            logger.warning("Search failed: %s", e)
            return ToolCallResult(
                success=False,
                error=f"搜索失败: {e}\n建议: 尝试更换关键词后重试",
            )
        except Exception as e:
            logger.error("Unexpected search error: %s", e)
            return ToolCallResult(success=False, error=f"搜索出错: {e}")


# ═══════════════════════════════════════════════════════════════════
# WeatherQueryTool
# ═══════════════════════════════════════════════════════════════════

_WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# wttr.in winddir16Point → 中文风向（气象习惯：偏 X 表示介于两位之间）
_WIND_DIR_ZH = {
    "N": "北",
    "NNE": "东北偏北",
    "NE": "东北",
    "ENE": "东北偏东",
    "E": "东",
    "ESE": "东南偏东",
    "SE": "东南",
    "SSE": "东南偏南",
    "S": "南",
    "SSW": "西南偏南",
    "SW": "西南",
    "WSW": "西南偏西",
    "W": "西",
    "WNW": "西北偏西",
    "NW": "西北",
    "NNW": "西北偏北",
}


class WeatherQueryTool(BaseTool):
    """查询城市天气信息。"""

    @property
    def meta(self) -> ToolMeta:
        return ToolMeta(
            name="weather_query",
            capability_tags=["network"],
            description=(
                "查询指定城市的天气实况与未来 1-3 天预报。实况为上游观测值，返回中会标注"
                "观测时刻，回答时请以该时刻判断数据新鲜度。"
            ),
            category="web",
            keywords=["weather", "天气", "气温", "温度", "下雨", "预报", "forecast"],
            param_schema={
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "城市名称（中文或英文）"},
                    "days": {
                        "type": "integer",
                        "description": "预报天数（1-3），默认 1 天",
                        "default": 1,
                        "minimum": 1,
                        "maximum": 3,
                    },
                },
                "required": ["city"],
            },
            is_core=False,
            source="builtin",
        )

    async def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        city = params.get("city", "")
        days = min(max(params.get("days", 1), 1), 3)

        if not city.strip():
            return ToolCallResult(success=False, error="City name cannot be empty")

        try:
            # 使用 wttr.in 免费天气 API（支持中文城市名）
            import urllib.parse

            encoded_city = urllib.parse.quote(city)
            # lang=zh 请求中文天气描述（wttr.in 当前常原样返回英文，代码会回退 weatherDesc）
            url = f"https://wttr.in/{encoded_city}?format=j1&lang=zh"
            # %T 只返回“当地时刻+时区偏移”（如 10:39:10+0800）。j1 常缺 localObsDateTime，
            # 只有 UTC 钟点的 observation_time，拿这个偏移才能换算出准确的当地观测时刻。
            time_url = f"https://wttr.in/{encoded_city}?format=%25T"

            async with httpx.AsyncClient(timeout=15) as client:
                headers = {"User-Agent": "CrescentBot/1.0"}
                # 两个请求并发，%T 失败不影响主结果
                results = await asyncio.gather(
                    client.get(url, headers=headers),
                    client.get(time_url, headers=headers),
                    return_exceptions=True,
                )
            response, time_response = results
            if isinstance(response, BaseException):
                raise response

            if response.status_code != 200:
                return ToolCallResult(
                    success=False,
                    error=f"Weather API returned status {response.status_code}",
                )

            local_time = ""
            if not isinstance(time_response, BaseException) and time_response.status_code == 200:
                local_time = time_response.text.strip()

            data = response.json()
            return ToolCallResult(
                success=True, result=self._format_weather(data, city, days, local_time)
            )

        except httpx.TimeoutException:
            return ToolCallResult(success=False, error=f"Weather query timed out for {city}")
        except httpx.RequestError as e:
            return ToolCallResult(success=False, error=f"Weather query failed: {e}")
        except Exception as e:
            logger.error("Weather query error: %s", e)
            return ToolCallResult(success=False, error=f"Failed to parse weather data: {e}")

    @staticmethod
    def _weather_desc(obj: dict[str, Any]) -> str:
        """取中/英天气描述（优先 wttr.in 的 lang_zh）。"""
        for key in ("lang_zh", "weatherDesc"):
            arr = obj.get(key) or []
            if isinstance(arr, list) and arr:
                value = str((arr[0] or {}).get("value", "")).strip()
                if value:
                    return value
        return "?"

    @staticmethod
    def _parse_clock(raw: str) -> datetime | None:
        """解析 ``HH:MM AM/PM`` 或 ``HH:MM`` 形式的钟点。"""
        for fmt in ("%I:%M %p", "%H:%M"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                continue
        return None

    @staticmethod
    def _fmt_age(age_min: float) -> str:
        """把滞后分钟数渲染成时长描述。"""
        if age_min < 1:
            return "刚刚"
        if age_min < 90:
            return f"约 {int(age_min)} 分钟前"
        if age_min < 48 * 60:
            return f"约 {age_min / 60:.1f} 小时前"
        return f"约 {age_min / 1440:.1f} 天前"

    @staticmethod
    def _parse_offset(raw: str) -> int | None:
        """从 wttr.in ``%T`` 值（如 ``10:39:10+0800``）解析城市时区偏移分钟数。"""
        match = re.search(r"([+-])(\d{2}):?(\d{2})\s*$", raw.strip())
        if not match:
            return None
        sign = 1 if match.group(1) == "+" else -1
        return sign * (int(match.group(2)) * 60 + int(match.group(3)))

    @staticmethod
    def _fmt_offset(offset_min: int) -> str:
        """把时区偏移分钟数渲染成 ``UTC+08:00``。"""
        sign = "+" if offset_min >= 0 else "-"
        hours, minutes = divmod(abs(offset_min), 60)
        return f"UTC{sign}{hours:02d}:{minutes:02d}"

    @staticmethod
    def _obs_time_line(
        current: dict[str, Any], base_date: str, tz_offset_min: int | None
    ) -> tuple[str, str]:
        """生成实况观测时刻行与滞后提示行。

        wttr.in 的实况可能来自数天前的缓存，只写 “Current” 会让 LLM 误以为那是此刻
        天气，因此必须给出带日期的观测时刻与滞后时长。按信息完整度分三档：

        1. ``localObsDateTime``：接口直接给出当地观测时刻，最准确；
        2. ``observation_time``（UTC 钟点）+ ``%T`` 的城市时区偏移（当前 wttr.in 的
           常态）：把 UTC 钟点换算成当地时刻，并用首日预报日期 ``base_date``（该城市
           当地日期）定住跨日部分；
        3. 仅有 ``observation_time``：按 ``base_date`` 拼候选时刻并在 ±1 天内取最接近
           现在者，只报 UTC 时刻，不臆断当地钟点。

        返回 (观测时刻行, 滞后提示行)——数据新鲜时提示行为空串。
        """
        utc_clock = WeatherQueryTool._parse_clock(
            str(current.get("observation_time") or "").strip()
        )
        local_dt: datetime | None = None
        for fmt in ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %H:%M"):
            try:
                local_dt = datetime.strptime(
                    str(current.get("localObsDateTime") or "").strip(), fmt
                )
                break
            except ValueError:
                continue

        base_dt: datetime | None = None
        try:
            base_dt = datetime.strptime(base_date, "%Y-%m-%d")
        except ValueError:
            base_dt = None

        now_utc = datetime.now(UTC)
        age_min: float | None = None
        observed_utc: datetime | None = None
        local_wall: datetime | None = None

        if local_dt is not None:
            # 1) 接口直接给了当地观测时刻
            local_wall = local_dt
            offset = tz_offset_min
            if offset is None and utc_clock is not None:
                # 当地钟点 - UTC 钟点 = 偏移，归一到 [-12h, +14h]
                offset = (local_dt.hour * 60 + local_dt.minute) - (
                    utc_clock.hour * 60 + utc_clock.minute
                )
                if offset < -12 * 60:
                    offset += 24 * 60
                elif offset > 14 * 60:
                    offset -= 24 * 60
            if offset is not None:
                observed_utc = (local_dt - timedelta(minutes=offset)).replace(tzinfo=UTC)
        elif utc_clock is not None and base_dt is not None:
            if tz_offset_min is not None:
                # 2) 当地日期 + 偏移已知：UTC 钟点加偏移即当地时刻，跨日方向唯一确定
                total_min = utc_clock.hour * 60 + utc_clock.minute + tz_offset_min
                shift = -1 if total_min >= 24 * 60 else (1 if total_min < 0 else 0)
                utc_date = base_dt.date() + timedelta(days=shift)
                observed_utc = datetime.combine(utc_date, utc_clock.time()).replace(tzinfo=UTC)
                local_wall = observed_utc + timedelta(minutes=tz_offset_min)
            else:
                # 3) 偏移未知：候选时刻里优先排除“未来”（只容忍 30 分钟时钟偏差）
                candidates: list[datetime] = []
                for day_shift in (-1, 0, 1):
                    day = base_dt.date() + timedelta(days=day_shift)
                    candidates.append(datetime.combine(day, utc_clock.time()).replace(tzinfo=UTC))
                not_future = [c for c in candidates if c <= now_utc + timedelta(minutes=30)]
                observed_utc = min(
                    not_future or candidates, key=lambda d: abs((d - now_utc).total_seconds())
                )

        if observed_utc is not None:
            age_min = (now_utc - observed_utc).total_seconds() / 60

        if local_wall is not None:
            if tz_offset_min is not None:
                tail = f"，当地时间 {WeatherQueryTool._fmt_offset(tz_offset_min)}"
            else:
                tail = "，当地时间"
            if age_min is not None:
                tail += f"，{WeatherQueryTool._fmt_age(age_min)}"
            line = (
                f"观测时刻：{local_wall:%Y-%m-%d %H:%M}"
                f"（{_WEEKDAY_ZH[local_wall.weekday()]}{tail}）"
            )
        elif observed_utc is not None and base_dt is not None:
            line = (
                f"观测时刻：{observed_utc:%Y-%m-%d %H:%M} UTC"
                f"（{WeatherQueryTool._fmt_age(age_min or 0.0)}；"
                f"该城市当地日期 {base_dt:%Y-%m-%d} {_WEEKDAY_ZH[base_dt.weekday()]}）"
            )
        else:
            # 接口未给时间信息：明确告知，避免 LLM 自动补成“现在”
            line = "观测时刻：接口未提供（不可当作此刻天气）"

        note = ""
        if age_min is not None and age_min > 180:
            note = (
                f"[注意] 实况为{WeatherQueryTool._fmt_age(age_min)}的观测值，可能已过时，"
                "不可当作此刻天气回答；如需最新实况请重新查询"
            )
        return line, note

    @staticmethod
    def _format_weather(data: dict[str, Any], city: str, days: int, local_time: str = "") -> str:
        """格式化天气数据为 LLM 易读文本（中文、含明确时刻）。

        ``local_time`` 为 wttr.in ``%T`` 的原始回包（如 ``10:39:10+0800``），用于把实况
        的 UTC 观测钟点换算成当地时刻；取不到时退化为只标注 UTC。
        """
        lines = [f"【天气查询】{city}"]

        # 命中位置：wttr.in 按城市名模糊匹配，回显实际解析到的地区
        areas = data.get("nearest_area") or []
        if areas:
            area = areas[0] or {}
            parts: list[str] = []
            for key in ("areaName", "region", "country"):
                arr = area.get(key) or []
                if isinstance(arr, list) and arr:
                    value = str((arr[0] or {}).get("value", "")).strip()
                    if value:
                        parts.append(value)
            if parts:
                lines.append(f"解析位置：{' / '.join(parts)}")
        # 首日预报日期 = 该数据所属的城市当地日期，用于消解实况时刻的跨日歧义
        forecasts = data.get("weather") or []
        base_date = str((forecasts[0] or {}).get("date") or "") if forecasts else ""

        lines.append(
            "数据来源：wttr.in ｜ 预报日期为该城市当地日期，标“实况当天”者即实况所处的那一天"
        )
        lines.append("")

        # ── 实况：标注观测时刻，避免被误读为“此刻”──
        current = (data.get("current_condition") or [{}])[0] or {}
        tz_offset_min = WeatherQueryTool._parse_offset(local_time)
        obs_line, stale_note = WeatherQueryTool._obs_time_line(current, base_date, tz_offset_min)
        lines.append("── 实况（观测时刻，非请求时刻）──")
        lines.append(obs_line)
        if stale_note:
            lines.append(stale_note)
        lines.append(f"天气：{WeatherQueryTool._weather_desc(current)}")
        lines.append(
            f"气温：{current.get('temp_C', '?')}°C（体感 {current.get('FeelsLikeC', '?')}°C）"
        )
        wind_dir = str(current.get("winddir16Point") or "").strip()
        wind_dir_zh = _WIND_DIR_ZH.get(wind_dir.upper(), wind_dir)
        wind = f"风：{current.get('windspeedKmph', '?')} km/h"
        if wind_dir_zh:
            wind += f" {wind_dir_zh}"
        lines.append(
            f"湿度：{current.get('humidity', '?')}% ｜ {wind} ｜ "
            f"能见度：{current.get('visibility', '?')} km"
        )

        # ── 预报 ──
        shown = min(days, len(forecasts))
        if shown:
            lines.append("")
            lines.append(f"── 未来 {shown} 天预报 ──")
            for day in forecasts[:shown]:
                date_text = str(day.get("date") or "?")
                weekday = ""
                try:
                    day_label = _WEEKDAY_ZH[datetime.strptime(date_text, "%Y-%m-%d").weekday()]
                except ValueError:
                    day_label = ""
                if day_label:
                    # 标记实况所属那天，便于 LLM 把“今天/明天”对齐到数据自身的时间基准
                    same_day = " · 实况当天" if date_text == base_date else ""
                    weekday = f"（{day_label}{same_day}）"
                # 取中午时段的天气描述
                hourly = day.get("hourly") or []
                noon = hourly[len(hourly) // 2] if hourly else {}
                lines.append(
                    f"{date_text}{weekday}：{day.get('mintempC', '?')}°C ~ "
                    f"{day.get('maxtempC', '?')}°C，{WeatherQueryTool._weather_desc(noon)}"
                )

                details: list[str] = []
                chances: list[int] = []
                for hour in hourly:
                    try:
                        chance = int(str(hour.get("chanceofrain", "")).strip())
                    except (TypeError, ValueError):
                        continue
                    chances.append(chance)
                if chances:
                    details.append(f"降水概率最高 {max(chances)}%")
                if day.get("uvIndex"):
                    details.append(f"紫外线指数 {day.get('uvIndex')}")
                astro = (day.get("astronomy") or [{}])[0] or {}
                details.append(
                    f"日出 {astro.get('sunrise', '?')} ｜ 日落 {astro.get('sunset', '?')}"
                )
                lines.append("   " + " ｜ ".join(details))

        return "\n".join(lines)
