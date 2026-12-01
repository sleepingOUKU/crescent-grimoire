"""文档加载器 — 文件/URL → 归一化纯文本。

支持:
  - .md/.txt/.rst/.py/.json/.csv → UTF-8 直读
  - .html / URL → readability + html2text（复用 web_tools 实现）
  - .pdf → pypdf（optional 依赖，缺失时明确报错，不静默降级）

归一化规则: 统一 \n、3+ 空行压成 2、保留标题行。

设计文档: docs/设计文档/知识库与RAG.md §4.4
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

# 文本类扩展名（直读 UTF-8，沿用 file_tools 的二进制黑名单思路）
_TEXT_EXTENSIONS = {".md", ".txt", ".rst", ".py", ".json", ".csv", ".log", ".yaml", ".yml", ".toml"}
_HTML_EXTENSIONS = {".html", ".htm"}


class LoadError(Exception):
    """文档加载失败（格式不支持/解析失败/依赖缺失）。"""


def normalize_text(text: str) -> str:
    """归一化正文：统一换行符、压缩连续空行、去除首尾空白。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def load_text_file(path: str | Path) -> str:
    """读取文本类文件（UTF-8，容错 BOM）。"""
    fp = Path(path)
    try:
        raw = fp.read_bytes()
        return raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        # 退而求其次：GBK（中文 Windows 常见编码）
        try:
            return raw.decode("gbk")
        except UnicodeDecodeError as e:
            raise LoadError(f"无法识别文件编码: {fp.name}") from e


def load_html_content(html: str) -> tuple[str, str]:
    """HTML → (title, markdown 正文)。复用 web_tools 的提取逻辑。"""
    from crescent.capability.tool.builtins.web_tools import (
        _extract_with_readability,
        _html_to_markdown,
    )

    title, clean_html = _extract_with_readability(html)
    markdown = _html_to_markdown(clean_html)
    return title or "", normalize_text(markdown)


def load_html_file(path: str | Path) -> tuple[str, str]:
    """读取本地 HTML 文件。Returns: (title, text)。"""
    html = load_text_file(path)
    return load_html_content(html)


async def load_url(url: str, timeout: int = 30) -> tuple[str, str]:
    """抓取 URL 并提取正文。Returns: (title, text)。"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        headers=headers,
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        if "html" not in content_type and "text" not in content_type:
            raise LoadError(f"URL 内容类型不支持: {content_type}")
        html = resp.text
    title, text = load_html_content(html)
    if not title:
        # readability 失败时用 URL 本身作为标题
        title = url
    return title, text


def load_pdf_file(path: str | Path) -> str:
    """PDF → 纯文本（pypdf optional 依赖，缺失时明确报错）。"""
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise LoadError(
            "PDF 解析需要安装可选依赖: pip install 'crescent-grimoire[knowledge]'"
        ) from e

    fp = Path(path)
    try:
        reader = PdfReader(str(fp))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as e:
        raise LoadError(f"PDF 解析失败: {fp.name}: {e}") from e

    text = "\n\n".join(p for p in pages if p.strip())
    if not text.strip():
        raise LoadError(f"PDF 无可提取文本（可能是扫描件）: {fp.name}")
    return text


def load_file(path: str | Path) -> tuple[str, str]:
    """按扩展名分派加载。Returns: (title, 归一化正文)。

    Raises:
        LoadError: 格式不支持或解析失败
    """
    fp = Path(path)
    if not fp.is_file():
        raise LoadError(f"文件不存在: {fp}")
    suffix = fp.suffix.lower()

    if suffix in _TEXT_EXTENSIONS:
        text = normalize_text(load_text_file(fp))
        if not text:
            raise LoadError(f"文件为空: {fp.name}")
        return fp.stem, text
    if suffix in _HTML_EXTENSIONS:
        title, text = load_html_file(fp)
        return title or fp.stem, text
    if suffix == ".pdf":
        text = normalize_text(load_pdf_file(fp))
        return fp.stem, text
    raise LoadError(f"不支持的文件格式: {suffix}（支持 {_sorted_exts()}）")


def _sorted_exts() -> str:
    exts = sorted(_TEXT_EXTENSIONS | _HTML_EXTENSIONS | {".pdf"})
    return ", ".join(exts)
