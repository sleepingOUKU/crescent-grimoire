"""DashScopeProvider — 阿里 DashScope（兼容模式）集成。

DashScope 兼容模式 API: https://dashscope.aliyuncs.com/compatible-mode/v1/
模型: qwen-turbo, qwen-plus, qwen-max 等
"""

from __future__ import annotations

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider


class DashScopeProvider(BaseOpenAICompatibleProvider):
    """阿里 DashScope 兼容 OpenAI 模式。

    API 地址: https://dashscope.aliyuncs.com/compatible-mode/v1/
    认证方式: Bearer Token (API Key)
    """

    _default_base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1/"
