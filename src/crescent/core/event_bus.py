"""Event bus — in-process publish/subscribe event system."""

from __future__ import annotations

import inspect
import logging
from collections import defaultdict
from collections.abc import Callable
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)


class EventType(StrEnum):
    """系统事件类型枚举。"""

    # 用户输入
    USER_INPUT_RECEIVED = "user_input_received"

    # 任务生命周期
    TASK_CREATED = "task_created"
    TASK_STARTED = "task_started"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_CANCELLED = "task_cancelled"

    # AgentLoop 生命周期
    AGENT_LOOP_START = "agent_loop_start"
    AGENT_LOOP_END = "agent_loop_end"
    AGENT_TASK_START = "agent_task_start"
    AGENT_TASK_END = "agent_task_end"

    # 工具执行
    TOOL_EXECUTE_START = "tool_execute_start"
    TOOL_EXECUTE_END = "tool_execute_end"

    # 干预
    INTERVENTION_RECEIVED = "intervention_received"

    # 上下文
    CONTEXT_BUILD_START = "context_build_start"
    CONTEXT_BUILD_END = "context_build_end"
    CONTEXT_COMPRESS_START = "context_compress_start"
    CONTEXT_COMPRESS_END = "context_compress_end"

    # 记忆
    MEMORY_EXTRACT_START = "memory_extract_start"
    MEMORY_EXTRACT_END = "memory_extract_end"

    # 会话
    SESSION_IDLE = "session_idle"

    # 队列
    QUEUE_STATUS_UPDATE = "queue_status_update"

    # 系统通知
    SYSTEM_NOTIFICATION = "system_notification"

    # 审批
    APPROVAL_NEEDED = "approval_needed"
    APPROVAL_RESOLVED = "approval_resolved"

    # 用户输入等待（customer_input 工具，仅 Web 渠道）
    CUSTOMER_INPUT_NEEDED = "customer_input_needed"
    CUSTOMER_INPUT_RESOLVED = "customer_input_resolved"

    # 主动聊天
    PROACTIVE_EVALUATION = "proactive_evaluation"
    PROACTIVE_MESSAGE_SENT = "proactive_message_sent"

    # 实时通信
    CHAT_MESSAGE = "chat_message"
    TASK_PROGRESS = "task_progress"
    MEMORY_CHANGED = "memory_changed"
    SCHEDULE_CHANGED = "schedule_changed"
    CONFIG_CHANGED = "config_changed"

    # 子 Agent 生命周期
    SUB_AGENT_START = "sub_agent_start"
    SUB_AGENT_PROGRESS = "sub_agent_progress"
    SUB_AGENT_END = "sub_agent_end"
    SUB_AGENTS_BATCH_START = "sub_agents_batch_start"
    SUB_AGENTS_BATCH_END = "sub_agents_batch_end"
    # 子 Agent 流式事件转发（token 级，供前端实时展示子 Agent 执行过程）
    SUB_AGENT_STREAM = "sub_agent_stream"


class EventBus:
    """进程内事件总线 — 发布/订阅模式。"""

    def __init__(self) -> None:
        self._subscribers: dict[EventType, list[Callable]] = defaultdict(list)

    def subscribe(self, event_type: EventType, callback: Callable) -> None:
        """注册事件回调。"""
        if callback not in self._subscribers[event_type]:
            self._subscribers[event_type].append(callback)
            logger.debug("事件订阅: %s -> %s", event_type.value, callback.__name__)

    def unsubscribe(self, event_type: EventType, callback: Callable) -> None:
        """移除事件回调。"""
        try:
            self._subscribers[event_type].remove(callback)
        except ValueError:
            pass

    async def publish(self, event_type: EventType, data: dict[str, Any] | None = None) -> None:
        """触发事件，依次调用所有回调（async: 需要 await 异步回调）。"""
        callbacks = self._subscribers[event_type]
        if callbacks:
            logger.debug("事件发布: %s, 订阅者=%d", event_type.value, len(callbacks))
        for callback in callbacks:
            try:
                if inspect.iscoroutinefunction(callback):
                    await callback(data)
                else:
                    callback(data)
            except Exception as e:
                logger.error("Event callback %s failed: %s", callback.__name__, e)

    def get_subscribers(self, event_type: EventType) -> list[Callable]:
        """获取某事件类型的所有订阅者。"""
        return list(self._subscribers[event_type])
