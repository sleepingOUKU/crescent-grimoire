"""OpenAICompatibleProvider — 通用 OpenAI 兼容 API 集成。

用户可自定义 base_url，适用于任何兼容 OpenAI Chat Completion 格式的服务。
"""

from __future__ import annotations

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider


class OpenAICompatibleProvider(BaseOpenAICompatibleProvider):
    """通用 OpenAI 兼容 Provider。

    适用于任何兼容 OpenAI Chat Completion 格式的第三方服务。
    用户通过 base_url 配置指定服务地址。

    与 OpenAIProvider（官方 API）的区别:
        - OpenAIProvider 默认 base_url 为 https://api.openai.com/v1/
        - OpenAICompatibleProvider 无默认 base_url，要求用户显式提供
    """

    _default_base_url = ""
