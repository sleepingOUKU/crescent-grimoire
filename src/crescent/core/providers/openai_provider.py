"""OpenAIProvider — OpenAI 官方 API 集成。

设计文档: docs/设计文档/LLM引擎与多模型路由.md
"""

from __future__ import annotations

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider


class OpenAIProvider(BaseOpenAICompatibleProvider):
    """OpenAI 官方 API 集成。

    支持 OpenAI 官方 API 及任何兼容 OpenAI 格式的第三方服务（通过 base_url 配置）。

    调用链路:
        LLMEngine.chat() → OpenAIProvider.chat(messages, tools, stream)
        → httpx.post("{base_url}/v1/chat/completions", ...)
    """

    _default_base_url = "https://api.openai.com/v1/"
