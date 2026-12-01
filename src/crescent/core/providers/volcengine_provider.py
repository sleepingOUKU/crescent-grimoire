"""VolcengineProvider — 火山引擎 Ark API 集成。

火山引擎 Ark API: https://ark.cn-beijing.volces.com/api/v3/
模型: doubao-*, deepseek-* 等
"""

from __future__ import annotations

from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider


class VolcengineProvider(BaseOpenAICompatibleProvider):
    """火山引擎 Ark API 集成。

    API 地址: https://ark.cn-beijing.volces.com/api/v3/
    认证方式: Bearer Token (API Key)
    """

    _default_base_url = "https://ark.cn-beijing.volces.com/api/v3/"
