"""渠道路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class ChannelUpdateRequest(BaseModel):
    """更新渠道配置请求。"""

    enabled: bool | None = None
    config: dict[str, Any] | None = None
