"""Unified input/output message models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from crescent.models.context import ImageRef

# 系统触发类消息 → 任务触发类型。
# 这类消息的 content 是「系统给 agent 的指令」而不是用户说的话，上下文层据此
# 以 role="system" 注入（见 ContextManager._build_user_input_message），
# 避免 agent 把自己的触发指令当成用户发言。
TRIGGER_TYPE_BY_MESSAGE_TYPE: dict[str, str] = {
    "proactive_message": "proactive",
    "scheduled_trigger": "schedule",
}


@dataclass
class ChannelMessage:
    """统一消息信封 — 所有输入源标准化为此结构。

    来自: IM 渠道 / Web WebSocket / SchedulerAgent
    """

    channel_type: str  # "qq" | "wechat" | "web" | "scheduler"
    user_id: str
    session_id: str
    content: str
    workspace_id: str
    message_type: str = (
        "user_text"  # "user_text" | "user_image" | "scheduled_trigger"
    )
    metadata: dict = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    images: list[ImageRef] = field(default_factory=list)


@dataclass
class ChannelResponse:
    """统一响应消息 — 输出到特定渠道。"""

    channel_type: str
    user_id: str
    session_id: str
    content: str
    response_type: str = (
        "chat"  # "chat" | "task_result" | "notification" | "intervention_ack" | "error"
    )
    metadata: dict = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    # 可选：目标账号（如微信多机器人场景）。由各渠道插件在 send_message 中
    # 自行消费，核心层不感知具体渠道实现。
    account_id: str | None = None
