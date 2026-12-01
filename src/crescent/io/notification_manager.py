"""NotificationManager — 通知投递管理器。

将 ProcessResult 投递到正确的渠道（IM 回送 / WebSocket 推送）。
根据 source 和配置路由到目标用户的首选投递渠道。

调用链路:
    TaskAgent → SessionManager → NotificationManager.notify(result)
    → ChannelListener.send_message(response) [IM 回送]
    → WebSocket 推送 [Web 前端]

设计文档: docs/设计文档/系统架构与数据流转.md §3
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from crescent.core.event_bus import EventType
from crescent.models.message import ChannelResponse
from crescent.models.process import ProcessResult

if TYPE_CHECKING:
    from crescent.capability.extension.listener_manager import ListenerManager
    from crescent.core.event_bus import EventBus

logger = logging.getLogger(__name__)


class NotificationManager:
    """通知投递管理器。

    职责:
        1. 接收 ProcessResult
        2. 根据 source 确定目标渠道
        3. 构造 ChannelResponse
        4. 通过 ListenerManager 获取目标 ChannelListener 并发送
        5. 同时通过 WebSocket 推送给 Web 前端

    调用链路:
        SessionManager → NotificationManager.notify(result, source)
        → ListenerManager.get_channel_listeners()
        → ChannelListener.send_message(response)
    """

    def __init__(
        self,
        listener_manager: ListenerManager,
        event_bus: EventBus,
        storage_manager: Any = None,
    ) -> None:
        self._listener_manager = listener_manager
        self._event_bus = event_bus
        self._storage_manager = storage_manager

    async def notify(
        self,
        result: ProcessResult,
        source: str = "web",
        user_id: str = "",
        session_id: str = "",
        target_channel: str | None = None,
        account_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """投递处理结果。

        通用约定（插件可插拔，核心层不认识具体渠道）：
          - 调用方（主动/定时模块）应先通过 Presence 解析出目标渠道与账号，
            并传入 target_channel / account_id。
          - 若未传 target_channel，则回落到 _determine_target_channel(source) 兜底。
          - 最终只按 target_channel 找到对应插件的通用 send_message 投递，
            不在核心层对 web/qq/wechat 等做 if/else 特判。

        Args:
            result: 处理结果。
            source: 来源渠道（用于兜底与审计）。
            user_id: 目标用户 ID。
            session_id: 会话 ID。
            target_channel: 显式指定的目标投递渠道（优先于 source）。
            account_id: 目标账号（如微信多机器人），由对应插件自行消费。
            metadata: 透传给渠道插件的元数据（如 QQ 的 qq_msg_type/qq_msg_id 等路由信息）。
        """
        target_channel = target_channel or self._determine_target_channel(source)
        response = self._build_response(
            result, source, user_id, session_id, account_id, target_channel, metadata
        )
        logger.debug(
            "通知投递: channel=%s, type=%s, user_id=%s", target_channel, result.type, user_id
        )
        await self.send_to_channel(target_channel, response)
        await self.broadcast_ws(
            "process_result",
            {
                "type": result.type,
                "content": result.content,
                "task_id": result.task_id,
                "session_id": session_id,
            },
        )

    async def send_to_channel(
        self,
        channel_type: str,
        response: ChannelResponse,
    ) -> None:
        """向指定 IM 渠道发送回复。"""
        listeners = self._listener_manager.get_channel_listeners()
        for listener in listeners:
            if hasattr(listener, "channel_type") and listener.channel_type == channel_type:
                try:
                    await listener.send_message(response)
                    return
                except Exception as e:
                    logger.error("Failed to send to channel %s: %s", channel_type, e)

    async def broadcast_ws(self, event_type: str, data: dict[str, Any]) -> None:
        """通过 WebSocket 广播事件到 Web 前端。"""
        await self._event_bus.publish(
            EventType.SYSTEM_NOTIFICATION,
            {"ws_event": event_type, "data": data},
        )

    def _build_response(
        self,
        result: ProcessResult,
        source: str,
        user_id: str,
        session_id: str,
        account_id: str | None = None,
        target_channel: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ChannelResponse:
        """从 ProcessResult 构造 ChannelResponse。

        channel_type 取实际投递渠道（target_channel），而非来源；
        account_id 透传给对应渠道插件自行消费；
        metadata 透传渠道路由信息（如 QQ 的 qq_msg_type/qq_msg_id）。
        """
        content = result.content or ""
        response_type = "chat"
        if result.type == "task_submitted":
            response_type = "notification"
            content = f"任务已提交: {result.task_id}"
        elif result.type == "intervention_applied":
            response_type = "intervention_ack"
        elif result.type == "task_result":
            response_type = "task_result"

        return ChannelResponse(
            channel_type=target_channel or source,
            user_id=user_id,
            session_id=session_id,
            content=content,
            response_type=response_type,
            account_id=account_id,
            metadata=metadata or {},
        )

    def _determine_target_channel(self, source: str) -> str:
        """兜底目标渠道：未显式指定 target_channel 时使用。

        P2-8: 改为查询 ListenerManager 已注册渠道集合判定——source 在已注册渠道中
        则返回 source，否则回落 web（WebSocket 始终可达）。不再硬编码渠道白名单
        （与「核心层不特判渠道」原则一致）。
        """
        try:
            registered = {ln.name for ln in self._listener_manager.get_channel_listeners()}
        except Exception:
            registered = set()
        if source in registered:
            return source
        return "web"
