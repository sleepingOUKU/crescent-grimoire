"""TaskRegistry — 运行中任务注册表。

纯内存数据结构，为 IntentResolver 的干预目标定位提供上下文。
TaskAgent 启动时注册，每轮循环更新近期操作，完成时注销。

设计文档: docs/设计文档/执行层.md §3
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class RunningTaskInfo:
    """运行中任务的信息摘要。"""

    task_id: str
    description: str
    user_id: str
    session_id: str = ""  # 所属会话，供会话级并行校验过滤
    workspace_id: str = ""  # 所属工作区，供任务面板展示与定位
    current_loop: int = 0
    recent_actions: list[dict[str, Any]] = field(default_factory=list)  # 最近 3 轮操作摘要
    started_at: str = field(default_factory=lambda: datetime.now().isoformat())
    intervention_queue: Any | None = None  # InterventionQueue 实例，避免循环导入用 Any


class TaskRegistry:
    """运行中任务注册表（内存字典）。

    不需要持久化（重启后 TaskAgent 重新注册）。

    调用链路:
        TaskAgent.execute_stream() → register(task_id, info)
        TaskAgent._execute_loop_stream() → update(task_id, recent_actions)
        TaskAgent 完成/失败 → unregister(task_id)
        IntentResolver → get_running_tasks(user_id, session_id)
    """

    def __init__(self) -> None:
        self._tasks: dict[str, RunningTaskInfo] = {}  # task_id → info

    def register(self, task_id: str, info: RunningTaskInfo) -> None:
        """注册运行中任务。"""
        self._tasks[task_id] = info

    def unregister(self, task_id: str) -> None:
        """注销任务（完成/失败/取消时调用）。"""
        self._tasks.pop(task_id, None)

    def update(self, task_id: str, current_loop: int, recent_actions: list[dict]) -> None:
        """更新任务的当前循环轮次和近期操作摘要。"""
        if task_id in self._tasks:
            self._tasks[task_id].current_loop = current_loop
            self._tasks[task_id].recent_actions = recent_actions[-3:]

    def get_running_tasks(
        self, user_id: str | None = None, session_id: str | None = None
    ) -> list[RunningTaskInfo]:
        """获取运行中任务列表。

        Args:
            user_id: 若指定，仅返回该用户的任务；否则返回所有。
            session_id: 若指定，仅返回该会话的任务（会话级并行校验）。
        """
        infos = self._tasks.values()
        if user_id is not None:
            infos = [info for info in infos if info.user_id == user_id]
        if session_id is not None:
            infos = [info for info in infos if info.session_id == session_id]
        return list(infos)

    def get_task(self, task_id: str) -> RunningTaskInfo | None:
        """按 ID 获取运行中任务信息。"""
        return self._tasks.get(task_id)

    def count(self, user_id: str | None = None) -> int:
        """运行中任务数量。"""
        if user_id is None:
            return len(self._tasks)
        return sum(1 for info in self._tasks.values() if info.user_id == user_id)
