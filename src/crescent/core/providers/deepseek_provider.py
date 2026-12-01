"""DeepSeekProvider — DeepSeek 官方 API 集成。

DeepSeek 官方 API: https://api.deepseek.com/v1/
模型: deepseek-chat, deepseek-reasoner
"""

from __future__ import annotations

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider


class DeepSeekProvider(BaseOpenAICompatibleProvider):
    """DeepSeek 官方 API 集成。

    API 地址: https://api.deepseek.com/v1/
    认证方式: Bearer Token
    """

    _default_base_url = "https://api.deepseek.com/v1/"
