"""ImageProcessor — 上下文图片处理器。

根据模型能力处理消息中的图片内容:
1. 模型支持多模态 → image_ref 加载为 base64 data URL，组装 list[dict] content
2. 模型不支持 → 图片转为文字占位符 [图片: xxx.jpg, 1024x768]
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from crescent.models.context import ChatMessage, ImageRef, make_image_content

if TYPE_CHECKING:
    from crescent.storage.image_storage import ImageStorage

logger = logging.getLogger(__name__)


class ImageProcessor:
    """上下文图片处理器 — 根据模型能力处理消息中的图片内容。

    三种模式:
    1. 模型支持多模态 → image_ref 加载为 base64 data URL，组装 list[dict] content
    2. 模型不支持 + agent 循环中 → 按工具的 supported_content_types 过滤
    3. 兜底 → 图片转为文字占位符 [图片: xxx.jpg, 1024x768]
    """

    def __init__(self, image_storage: ImageStorage, supports_multimodal: bool) -> None:
        self._storage = image_storage
        self._supports_multimodal = supports_multimodal

    async def process_messages(self, messages: list[ChatMessage]) -> list[ChatMessage]:
        """处理消息列表中的图片引用。

        对每个带有 image_refs 的消息:
        - 多模态模型: 加载 base64 → 组装 list[dict] content
        - 非多模态模型: 转为文字占位符
        """
        processed: list[ChatMessage] = []
        for msg in messages:
            if msg.image_refs:
                msg = await self._process_single_message(msg)
            processed.append(msg)
        return processed

    async def _process_single_message(self, msg: ChatMessage) -> ChatMessage:
        """处理单条消息的图片引用。"""
        if self._supports_multimodal:
            return await self._convert_to_multimodal(msg)
        return self._convert_to_placeholder(msg)

    async def _convert_to_multimodal(self, msg: ChatMessage) -> ChatMessage:
        """多模态模式: 加载图片 base64 并组装 list[dict] content。"""
        image_urls: list[dict] = []
        for ref in msg.image_refs:
            try:
                data_url = await self._storage.load_base64(ref)
                image_urls.append({"url": data_url})
            except FileNotFoundError:
                logger.warning("Image not found: %s, using placeholder", ref.path)
                # 单张加载失败，用占位符替代
                image_urls.append({"url": self.image_to_placeholder(ref)})

        text = msg.content if isinstance(msg.content, str) else msg.text_content
        new_content = make_image_content(text, image_urls)
        return ChatMessage(
            role=msg.role,
            content=new_content,
            name=msg.name,
            tool_call_id=msg.tool_call_id,
        )

    @staticmethod
    def _convert_to_placeholder(msg: ChatMessage) -> ChatMessage:
        """非多模态模式: 图片转为文字占位符。"""
        text = msg.content if isinstance(msg.content, str) else msg.text_content
        placeholders = [ImageProcessor.image_to_placeholder(ref) for ref in msg.image_refs]
        combined = text + "\n" + "\n".join(placeholders) if text else "\n".join(placeholders)
        return ChatMessage(
            role=msg.role,
            content=combined,
            name=msg.name,
            tool_call_id=msg.tool_call_id,
        )

    @staticmethod
    def image_to_placeholder(ref: ImageRef) -> str:
        """图片转文字占位符: [图片: xxx.jpg, 1024x768]"""
        parts = [ref.path.split("/")[-1]] if ref.path else ["unknown"]
        if ref.width and ref.height:
            parts.append(f"{ref.width}x{ref.height}")
        if ref.size_bytes:
            from crescent.capability.tool.base import ToolContext

            parts.append(ToolContext.format_size(ref.size_bytes))
        return f"[图片: {', '.join(parts)}]"

    async def process_image_refs(self, image_refs: list[ImageRef]) -> list[dict] | str:
        """将 ImageRef 列表转换为适合当前模型的内容格式。

        多模态模型: 返回 list[dict] (image_url 格式)
        非多模态模型: 返回 str (占位符文本)
        """
        if not image_refs:
            return ""

        if self._supports_multimodal:
            results: list[dict] = []
            for ref in image_refs:
                try:
                    data_url = await self._storage.load_base64(ref)
                    results.append({"url": data_url})
                except FileNotFoundError:
                    results.append({"url": self.image_to_placeholder(ref)})
            return results

        return "\n".join(self.image_to_placeholder(ref) for ref in image_refs)
