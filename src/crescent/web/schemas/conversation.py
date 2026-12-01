"""对话路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from crescent.models.constants import OWNER_USER_ID


class SendMessageRequest(BaseModel):
    """发送消息请求体。"""

    content: str = Field(..., description="消息内容", examples=["帮我写一封邮件"])
    channel_type: str = Field(
        "web",
        description="渠道类型: web / qq / wechat / scheduler",
    )
    user_id: str = Field(OWNER_USER_ID, description="用户标识（单人助手固定为唯一用户）")
    session_id: str = Field("", description="会话 ID，为空则自动分配")
    workspace_id: str = Field(..., description="所属工作空间/项目 ID")
    message_type: str = Field(
        "user_text",
        description="消息类型: user_text / user_image / scheduled_trigger",
    )
    metadata: dict[str, Any] = Field(default_factory=dict, description="附加元数据")
    images: list[dict[str, Any]] = Field(
        default_factory=list,
        description="图片引用列表，每项包含 path, mime_type, width, height, size_bytes",
    )
    stream: bool = Field(
        False,
        description="是否启用流式回复（仅 Web 渠道有效），返回 request_id 供 SSE 订阅",
    )


class SendMessageResponse(BaseModel):
    """发送消息响应体。

    type 可选值:
    - chat_response: 聊天回复
    - task_submitted: 新任务已提交（同步回执，不落会话历史）
    - intervention_applied: 干预指令已注入
    - intervention_target_query: 需要用户选择干预目标
    - confirm_intent: 需要用户确认意图
    """

    type: str = Field(..., description="响应类型（见上方说明）")
    content: str | None = Field(None, description="回复内容")
    session_id: str | None = Field(None, description="会话 ID（首次对话时由后端分配）")
    task_id: str | None = Field(None, description="关联的任务 ID")
    request_id: str | None = Field(None, description="流式请求 ID（type=streaming 时返回）")
    target_task_id: str | None = Field(None, description="干预目标任务 ID")
    candidates: list[dict[str, Any]] | None = Field(None, description="候选任务列表（干预时返回）")
    suggested_intent: str | None = Field(None, description="建议的意图标识")
    metadata: dict[str, Any] = Field(default_factory=dict, description="附加元数据")
