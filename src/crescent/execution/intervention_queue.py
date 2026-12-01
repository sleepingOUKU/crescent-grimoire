"""InterventionQueue — 任务干预队列。

每个 TaskAgent 实例拥有独立的 InterventionQueue。
用户在任务执行中发送干预指令，在下一轮 AgentLoop 开始时消费。

设计文档: docs/设计文档/执行层.md §5
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class InterventionMessage:
    """干预消息。"""

    content: str
    source: str = "user"  # "user" | "system"
    priority: str = "info"  # "info"（仅注入上下文）| "force_stop"（系统级中断）
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())


class InterventionQueue:
    """任务干预队列（每 TaskAgent 实例独立）。

    干预指令不中断当前循环，仅在下一轮循环开始时通过 pop_all() 消费。

    调用链路:
        IntentResolver → push(message) [通过 target_task_id 路由到正确的队列]
        TaskAgent._execute_loop_stream() → pop_all() [循环开始时消费]
    """

    def __init__(self) -> None:
        self._queue: list[InterventionMessage] = []

    def push(self, content: str, source: str = "user", priority: str = "info") -> None:
        """向队列推送干预消息。"""
        msg = InterventionMessage(content=content, source=source, priority=priority)
        self._queue.append(msg)

    def pop_all(self) -> list[InterventionMessage]:
        """弹出并清空队列中所有干预消息。

        Returns:
            当前队列中的所有干预消息（可能为空列表）。
        """
        messages = list(self._queue)
        self._queue.clear()
        return messages

    def is_empty(self) -> bool:
        """队列是否为空。"""
        return len(self._queue) == 0

    def peek(self) -> list[InterventionMessage]:
        """查看队列中的干预消息（不弹出）。"""
        return list(self._queue)
