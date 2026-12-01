"""主动聊天路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ProactiveConfigUpdate(BaseModel):
    """更新主动聊天配置请求（所有字段可选）。"""

    enabled: bool | None = Field(None, description="是否启用")
    evaluation_interval_minutes: int | None = Field(
        None, description="评估周期（分钟）", ge=5, le=120
    )
    min_interval_minutes: int | None = Field(
        None, description="最小消息间隔（分钟）", ge=10, le=480
    )
    quiet_hours_start: str | None = Field(None, description="免打扰开始 (HH:MM)")
    quiet_hours_end: str | None = Field(None, description="免打扰结束 (HH:MM)")
    max_daily_messages: int | None = Field(
        None, description="每日最大延续消息数（仅限对话延续场景）", ge=1, le=20
    )
    enabled_scenes: list[str] | None = Field(None, description="启用的场景列表")


class ToggleRequest(BaseModel):
    """启用/禁用请求。"""

    enabled: bool = Field(..., description="是否启用")
