"""IM 渠道入站图片通用辅助。

各渠道（QQ / 微信）normalize 阶段把图片引用放入 ChannelMessage.metadata，
异步分发阶段经本模块下载并保存到 ImageStorage，填充 message.images，
后续由核心多模态管线（校验 → task.metadata → ContextManager image_refs）接管。

会话目录预判: IM 渠道会话是固定 ID（general_main / channel_{type}），
渠道侧按自身配置的 is_general_assistant 即可确定性预判存图目录，
与 SessionManager._resolve_session 的路由结果一致。
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from crescent.models.constants import (
    CHANNEL_WORKSPACE_ID,
    GENERAL_SESSION_ID,
    GENERAL_WORKSPACE_ID,
    channel_session_id,
)

logger = logging.getLogger(__name__)

# 入站图片大小上限（与 Web 上传限制一致）
MAX_INBOUND_IMAGE_BYTES = 10 * 1024 * 1024
# 入站文件大小上限（文件通常大于图片，放宽至 50MB）
MAX_INBOUND_FILE_BYTES = 50 * 1024 * 1024
# 小文本文件直接内联进消息正文的阈值（超过或二进制则给 LLM 文件路径）
TEXT_INLINE_MAX_BYTES = 8 * 1024
_DOWNLOAD_TIMEOUT = 30.0


def normalize_url(url: str) -> str:
    """规范化附件 URL：QQ 附件可能返回不带 scheme 的 // 开头地址，补 https:。"""
    if url.startswith("//"):
        return "https:" + url
    return url


def sniff_mime(data: bytes) -> str:
    """按魔数嗅探图片 MIME（微信 CDN 不告知格式，QQ content_type 可能缺失）。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def decode_text_if_small(data: bytes, max_bytes: int = TEXT_INLINE_MAX_BYTES) -> str | None:
    """小文本文件返回解码内容，超过阈值或二进制（UTF-8 解码失败）返回 None。"""
    if len(data) > max_bytes:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def inbound_session_id(channel_type: str, config: dict[str, Any] | None) -> str:
    """预判入站消息的归属会话 ID（用于 ImageStorage 目录归档）。

    与 SessionManager._resolve_session 的 IM 渠道路由规则一致：
    is_general_assistant（默认 true）→ 通用助手会话；否则 → 渠道专属会话。
    """
    is_general = (config or {}).get("is_general_assistant", True)
    return GENERAL_SESSION_ID if is_general else channel_session_id(channel_type)


def inbound_workspace_id(channel_type: str, config: dict[str, Any] | None) -> str:
    """预判入站消息的归属工作区 ID（用于 ImageStorage 目录归档）。

    与 inbound_session_id 同规则：is_general_assistant（默认 true）→
    通用工作区；否则 → 渠道工作区。
    """
    is_general = (config or {}).get("is_general_assistant", True)
    return GENERAL_WORKSPACE_ID if is_general else CHANNEL_WORKSPACE_ID


async def download_bytes(
    url: str,
    *,
    max_bytes: int = MAX_INBOUND_IMAGE_BYTES,
    timeout: float = _DOWNLOAD_TIMEOUT,
) -> bytes:
    """下载 URL 内容，超限抛 ValueError，HTTP 错误抛 httpx.HTTPStatusError。"""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.content
    if len(data) > max_bytes:
        raise ValueError(f"附件大小 {len(data)} 超过上限 {max_bytes}")
    return data
