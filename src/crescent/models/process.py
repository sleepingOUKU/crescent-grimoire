"""Process result models."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ProcessResult:
    """SessionManager.process_input() 的返回类型。

    type 可选值:
      - "chat_response": 聊天回复
      - "task_submitted": 新任务已提交
      - "task_queue_full": 会话任务队列已满，拒绝入队
      - "session_busy": Web 单任务门控，会话忙时拒绝新请求
      - "intervention_applied": 干预指令已注入
      - "intervention_target_query": 需要用户选择干预目标
      - "confirm_intent": 需要用户确认意图
      - "slash_command": 斜杠指令响应
      - "query_status": 任务状态查询回复（不入会话历史，仅后台留档）
      - "queued_task_modified": 排队任务描述已修改
      - "queued_task_cancelled": 排队任务已删除
      - "queued_task_op_failed": 排队任务操作失败
    """

    type: str
    content: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    target_task_id: str | None = None
    candidates: list | None = None
    suggested_intent: str | None = None
    request_id: str | None = None
    metadata: dict = field(default_factory=dict)
