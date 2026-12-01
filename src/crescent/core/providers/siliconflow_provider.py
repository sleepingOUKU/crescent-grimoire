"""SiliconFlowProvider — SiliconFlow 云端 API 集成。

通过 httpx.AsyncClient 调用 SiliconFlow OpenAI 兼容接口。

设计文档: docs/设计文档/LLM引擎与多模型路由.md
"""

from __future__ import annotations

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider


class SiliconFlowProvider(BaseOpenAICompatibleProvider):
    """SiliconFlow 云端 API 集成。

    通过 SiliconFlow OpenAI 兼容接口调用云端模型。

    调用链路:
        LLMEngine.chat() -> SiliconFlowProvider.chat(messages, tools, stream)
        -> httpx.AsyncClient.post("{base_url}chat/completions", ...)
    """

    _default_base_url = "https://api.siliconflow.cn/v1/"
