"""ResultPersisterMixin — 循环结果 / pinned / 会话写回 / 完成-取消-失败 IO。"""

from __future__ import annotations

import logging
from datetime import datetime

from crescent.core.event_bus import EventType
from crescent.models.task import AgentLoop, Task, loop_executes

logger = logging.getLogger(__name__)


def loop_to_event(loop: AgentLoop) -> dict:
    """把 AgentLoop 序列化为 task_loop.jsonl 的一行事件。

    除正常每轮追加（``_save_loop_result``）外，delegation 唤醒时也用它把子 Agent
    结果补写进**派发轮**：同一 ``loop_index`` 追加一条更新事件，读者按
    ``loop_index`` 去重取最后一条（见 StoreTask.get_task_with_loops）。

    thinking 原样落盘（仅审计/时间线用，不回灌上下文）；``executes`` 是本轮
    全部工具执行（含 delegation 唤醒补写的子 Agent 结果），压缩与回灌都以它为准。
    """
    all_execs = loop_executes(loop)
    has_tool = bool(all_execs)
    event = {
        "ts": loop.timestamp,
        "loop_index": loop.loop_index,
        "phase": "tool_call" if has_tool else "llm_response",
        "thinking": loop.thinking,
        "summary": loop.summary,
        "token_usage": loop.token_usage,
        "prompt_tokens": loop.prompt_tokens,
        "completion_tokens": loop.completion_tokens,
    }
    if has_tool:
        first = all_execs[0]
        event["tool_name"] = first.get("tool_name", "")
        event["tool_params"] = first.get("tool_params", {})
        event["tool_result"] = first.get("tool_result", "")
        event["tool_success"] = first.get("success", False)
    else:
        event["content"] = loop.thinking.get("result", "") if loop.thinking else ""
    event["execute"] = loop.execute
    # 单轮多调用的本轮全量执行记录（回放/审计用）
    event["executes"] = all_execs
    event["delegations"] = list(loop.delegations or [])
    event["waiting_children"] = loop.waiting_children
    if loop.compress:
        event["compress"] = {
            "success": loop.compress.success,
            "result": loop.compress.result,
            "loop_range": loop.compress.loop_range,
        }
    return event


class ResultPersisterMixin:
    """AgentLoop 结果持久化与任务终态 IO。"""

    async def _handle_task_completion_io(self, task: Task, result_text: str) -> None:
        """保存任务结果并发布完成事件。

         子任务仅保存自身记录，不写回会话、不发布顶层完成事件——子 Agent 结果
         由 DelegationWatcher 唤醒父任务时回填进派发轮 loop 的工具结果。
        """
        await self._storage.save_task(task)

        if self._is_sub_task(task):
            return

        # 序列化 agent_loops 供 WebSocket 事件和 session 消息使用
        from crescent.models.task import agent_loop_to_dict

        loops_data = [agent_loop_to_dict(loop) for loop in task.agent_loops]

        await self._write_task_result_to_session(task, result_text)
        await self._event_bus.publish(
            EventType.TASK_COMPLETED,
            {
                "task_id": task.task_id,
                "result": result_text,
                "session_id": task.session_id,
                "user_id": task.user_id,
                "workspace_id": task.workspace_id,
                "description": task.description,
                "iterations": len(task.agent_loops),
                "total_tokens": task.total_tokens,
                "agent_loops": loops_data,
                "metadata": task.metadata,
            },
        )
        await self._event_bus.publish(
            EventType.AGENT_TASK_END,
            {
                "task_id": task.task_id,
                "session_id": task.session_id,
                "user_id": task.user_id,
                "workspace_id": task.workspace_id,
                "result": result_text,
                "agent_loops_count": len(task.agent_loops),
            },
        )

    async def _handle_task_cancellation(self, task: Task) -> None:
        """处理任务取消: 保存状态 + 发布取消事件。

        取消作为一种最终结果：已处理的执行流程（agent_loops）随事件/会话消息
        一并透出，前端据此保留展示已处理流程，而非只展示"已取消"。
        """
        task.completed_at = datetime.now().isoformat()
        await self._storage.save_task(task)
        # 子任务不写回会话、不发布顶层事件（内嵌在父任务中展示）
        if self._is_sub_task(task):
            return
        from crescent.models.task import agent_loop_to_dict

        loops_data = [agent_loop_to_dict(loop) for loop in task.agent_loops]
        await self._write_task_result_to_session(task, "任务已被取消", cancelled=True)
        await self._event_bus.publish(
            EventType.TASK_COMPLETED,
            {
                "task_id": task.task_id,
                "result": "任务已被取消",
                "session_id": task.session_id,
                "user_id": task.user_id,
                "workspace_id": task.workspace_id,
                "description": task.description,
                "iterations": len(task.agent_loops),
                "total_tokens": task.total_tokens,
                "agent_loops": loops_data,
                "cancelled": True,
                "metadata": task.metadata,
            },
        )
        await self._event_bus.publish(
            EventType.AGENT_TASK_END,
            {
                "task_id": task.task_id,
                "session_id": task.session_id,
                "user_id": task.user_id,
                "workspace_id": task.workspace_id,
                "result": "任务已被取消",
                "agent_loops_count": len(task.agent_loops),
                "cancelled": True,
            },
        )
        logger.info(
            "Task %s 已取消: loops=%d, total_tokens=%d",
            task.task_id,
            len(task.agent_loops),
            task.total_tokens,
        )

    async def _handle_task_failure_io(self, task: Task, error: Exception) -> None:
        """保存失败状态并发布错误事件。"""
        await self._storage.save_task(task)
        if self._is_sub_task(task):
            return
        await self._event_bus.publish(
            EventType.TASK_FAILED,
            {
                "task_id": task.task_id,
                "error": str(error),
                "session_id": task.session_id,
                "workspace_id": task.workspace_id,
                "description": task.description,
                "iterations": len(task.agent_loops),
            },
        )

    async def _save_loop_result(self, task: Task, loop: AgentLoop) -> None:
        """将 AgentLoop 结果持久化到 task_loop.jsonl + 更新任务元数据快照。

        按存储层设计 docs/设计文档/存储层设计.md:
        - 每轮追加一行到 task_loop.jsonl（O(1)）
        - 同步更新任务元数据的 current_loop / updated_at
        """
        # 追加到 task_loop.jsonl（按 docs/设计文档/存储层设计.md 格式）
        event = loop_to_event(loop)
        # 先写任务元数据，再追加 task_loop.jsonl（任务目录由追加时创建）
        task.updated_at = loop.timestamp
        await self._storage.save_task(task)
        await self._storage.append_task_event(task, event)

    async def _process_loop_summary(self, task: Task, agent_loop: AgentLoop, parsed: dict) -> None:
        """处理每轮 NOTE：写入会话级 NOTE 池（跨任务持久，见 ContextManager.append_note）。

        - NOTE 原文随本轮 loop 落盘 task_loop.jsonl，同时进 NOTE 池；池本身也
          持久化到 sessions/<sid>/pinned.json，重启后仍在。
        - pin_replace=N：替换池中第 N 条（0 起、0 最旧）；pin_replace="3,5"：
          把这几条合并成一条（-N +1，见 ContextManager.append_note）；
          未指定时追加，池满由 ContextManager 按 FIFO 淘汰最旧。
        - 池跨任务持续，仅 /clear 清空；子任务不建池：避免污染父任务同一 session 的池。
        """
        summary_text = (parsed.get("summary", "") or "").strip()
        if not summary_text or not task.session_id:
            return
        if self._is_sub_task(task):
            return

        pin_replace_idx = parsed.get("summary_pin_replace")
        await self._context.append_note(
            task.session_id,
            task.task_id,
            agent_loop.loop_index,
            summary_text,
            replace_idx=(
                pin_replace_idx
                if isinstance(pin_replace_idx, (int, list, tuple))
                else None
            ),
        )
        logger.debug(
            "NOTE 入池: task=%s, loop=%d, replace=%s, content=%.30s",
            task.task_id,
            agent_loop.loop_index,
            pin_replace_idx,
            summary_text,
        )

    async def _write_task_result_to_session(
        self, task: Task, result_text: str, cancelled: bool = False
    ) -> None:
        """向关联会话追加任务结果摘要消息。

        注意：不再存储完整 agent_loops，前端需要时通过 /api/tasks/{task_id} 按需加载。
        完整执行过程已存储在 task_loop.jsonl 中。
        """
        if not task.session_id:
            logger.warning("Task %s has no session_id, skipping session writeback", task.task_id)
            return

        session = await self._storage.get_session(task.session_id)
        if session is None:
            logger.info(
                "Session %s not found for task %s, result preserved in task only",
                task.session_id,
                task.task_id,
            )
            return

        msg_data = {
            "ts": datetime.now().isoformat(),
            "role": "assistant",
            "type": "task_result",
            "task_id": task.task_id,
            "workspace_id": task.workspace_id,
            # 任务创建时间（= 用户发言时间）：上下文回灌前序任务时还原
            # 「【用户消息】（发言时间）」形态，与实时组装字节一致（缓存前缀稳定）
            "created_at": task.created_at or "",
        }
        # 添加执行元数据供前端展示
        if task.created_at and task.completed_at:
            try:
                t0 = datetime.fromisoformat(task.created_at)
                t1 = datetime.fromisoformat(task.completed_at)
                elapsed_secs = (t1 - t0).total_seconds()
                if elapsed_secs >= 60:
                    msg_data["elapsed"] = f"{int(elapsed_secs // 60)}m {int(elapsed_secs % 60)}s"
                else:
                    msg_data["elapsed"] = f"{elapsed_secs:.1f}s"
            except (ValueError, TypeError):
                pass
        msg_data["iterations"] = len(task.agent_loops)
        if cancelled:
            # 前端据此将取消作为最终结果卡片渲染（保留已处理流程）
            msg_data["cancelled"] = True
        # 结构化字段单一数据源：description 为任务描述，result 为结果全文，
        # 不再写入 content 拼接文本
        msg_data["description"] = task.description
        msg_data["result"] = result_text
        # 优化：不再存储 agent_loops，前端按需从 /api/tasks/{task_id} 加载
        await self._storage.append_session_message(task.session_id, msg_data)
