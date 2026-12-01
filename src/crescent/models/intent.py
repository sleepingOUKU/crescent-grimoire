"""Intent resolution models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class IntentType(StrEnum):
    """意图类型枚举。"""

    CHAT = "chat"
    NEW_TASK = "new_task"
    INTERVENTION = "intervention"
    # 会话级多任务队列扩展（docs/其他文档/会话级任务串行与多任务队列设计.md §4.2）
    MODIFY_QUEUED = "modify_queued"  # 修改排队中任务的描述
    CANCEL_QUEUED = "cancel_queued"  # 删除排队中任务
    QUERY_STATUS = "query_status"  # 查询运行中/排队中任务状态
    SCHEDULED_TRIGGER = "scheduled_trigger"


@dataclass
class RunningTaskSummary:
    """运行中任务摘要 — TaskRegistry 提供给 IntentResolver。"""

    task_id: str
    description: str
    current_loop: int
    started_at: str
    recent_actions: list[dict] = field(default_factory=list)


@dataclass
class WaitingTaskSummary:
    """排队中任务摘要 — TaskQueue 提供给 IntentResolver。"""

    task_id: str
    description: str
    position: int  # 队列位次（1 起）


@dataclass
class IntentResult:
    """IntentResolver.resolve() 的输出。"""

    intent: IntentType
    confidence: float = 0.0
    need_confirm: bool = False
    target_task_id: str | None = None
    chat_content: str | None = None
    task_description: str | None = None
    metadata: dict = field(default_factory=dict)


@dataclass
class InterventionTargetQuery:
    """当无法确定干预目标时，返回给用户选择。"""

    user_input: str
    candidates: list[RunningTaskSummary] = field(default_factory=list)
    message: str = ""
