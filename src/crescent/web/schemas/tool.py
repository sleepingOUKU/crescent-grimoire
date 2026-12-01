"""工具路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel


class ToggleRequest(BaseModel):
    """工具启用/禁用请求。"""

    enabled: bool = True
