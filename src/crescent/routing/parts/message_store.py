"""MessageStoreMixin — 会话消息持久化与计数。"""

from __future__ import annotations

import logging
from typing import Any

from crescent.models.message import ChannelMessage
from crescent.models.process import ProcessResult

logger = logging.getLogger(__name__)

# 不落会话历史的响应类型。
#
# ``task_submitted``（「任务已提交」占位）只是 TaskQueue 的同步回执，没有任何读取方
# 依赖它落盘：
#   - LLM 上下文只认 ``role="user"`` 与 ``type="task_result"`` 两类行
#     （``context_manager._collect_task_turns``），占位行进不了 prompt
#   - IM 渠道在 ``channels/service._on_inbound`` 已对 task_submitted 提前 return，
#     最终结果经 TASK_COMPLETED 事件的 ``result`` 回投，与落盘解耦
#   - 前端运行态由 ``task_started`` WS 与 ``/api/tasks/running`` 兜底
#
# 落盘反而有害：该行不含 ``workspace_id``，会让 ``conversation.get_session_context_info``
# 的倒序扫描（取最近一条带 task_id 的行）拿不到工作区 → 上下文长度显示 0；会话列表
# 预览也会被这条占位文本顶替掉用户发言。
NON_PERSISTED_RESULT_TYPES: frozenset[str] = frozenset({"task_submitted"})


class MessageStoreMixin:
    """用户消息 / 助手响应的持久化与消息计数。"""

    def _ensure_task_id(self, message: ChannelMessage) -> str:
        """预分配并记忆本条消息将要创建的任务 ID（幂等）。

        用户行先于任务创建落盘，故任务 ID 必须在落盘前定好；``_create_user_task``
        会复用 ``message.metadata["task_id"]``，保证 User 行与 Task 一致。
        """
        if message.metadata is None:
            message.metadata = {}
        task_id = message.metadata.get("task_id")
        if not task_id:
            from crescent.utils.id_generator import generate_id

            task_id = generate_id()
            message.metadata["task_id"] = task_id
        return str(task_id)

    async def _save_message(self, message: ChannelMessage) -> None:
        """将用户消息持久化到 session_messages.jsonl 并更新元数据。

        ``task_id``：用户行是会话单元流里 ``User(T)`` 单元的落盘形态，压缩游标
        按 ``task_id`` 反查该任务的 User 行（见 docs/审查与方案/上下文压缩目标形态.md §2）。因此凡是会创建
        任务的消息，落盘前都要由调用方先经 ``_ensure_task_id()`` 预分配 task_id
        写入 ``message.metadata``——任务创建在落盘之后，预分配才能让两者一致。
        """
        now = message.timestamp
        msg_data: dict[str, Any] = {
            "ts": now,
            "role": "user",
            "content": message.content,
            "user_id": message.user_id,
            "channel": message.channel_type,
            "message_type": message.message_type,
            "workspace_id": message.workspace_id,
        }
        task_id = (message.metadata or {}).get("task_id")
        if task_id:
            msg_data["task_id"] = task_id
        if message.images:
            msg_data["images"] = [img.to_dict() for img in message.images]
        await self._storage.append_session_message(message.session_id, msg_data)
        await self._increment_message_count(message.session_id)
        await self._storage.update_session(message.session_id, {"last_active_at": now})

    async def _save_response(self, session_id: str, result: ProcessResult) -> None:
        """将处理结果持久化并更新元数据。

        ``result.type`` 命中 ``NON_PERSISTED_RESULT_TYPES`` 时整条跳过：既不写行，
        也不递增 ``message_count``、不更新 ``last_active_at``。会话元数据里的
        ``message_count`` 与 ``session_messages.jsonl`` 的物理行数是成对维护的
        （``clear_session_messages`` 清空文件时一并清零），空增会让会话列表的计数虚高。
        用户行已在本方法之前落盘并刷过活跃时间，无信息丢失。
        """
        from crescent.routing.session_manager import _now_iso

        if result.type in NON_PERSISTED_RESULT_TYPES:
            logger.debug(
                "跳过会话落盘: session_id=%s, type=%s（占位回执，非对话内容）",
                session_id,
                result.type,
            )
            return

        now = _now_iso()
        await self._storage.append_session_message(
            session_id,
            {
                "ts": now,
                "role": "assistant",
                "type": result.type,
                "content": result.content or "",
                "task_id": result.task_id,
            },
        )
        await self._increment_message_count(session_id)
        await self._storage.update_session(session_id, {"last_active_at": now})

    async def _increment_message_count(self, session_id: str) -> None:
        """递增会话消息计数（P2-7: 委托 StorageManager 原子自增，避免并发 RMW 丢计数）。"""
        await self._storage.increment_message_count(session_id)
