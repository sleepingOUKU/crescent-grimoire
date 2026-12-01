"""WebSocket 管理。

单 WebSocket 端点，支持频道订阅模型。
三个频道: chat（自动订阅）、task:{task_id}（按需）、system（按需）。

设计文档: docs/设计文档/Web层.md §5
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)


class WebSocketManager:
    """WebSocket 连接管理器。

    职责:
        1. 管理 WebSocket 连接（连接/断开）
        2. 频道订阅/退订
        3. 向指定频道广播事件
        4. 处理客户端消息（subscribe / unsubscribe / ping）

        注：customer_input 的用户回答通过 REST API
        （POST /api/tools/customer-input/{request_id}/respond）回传，不走本 WS 上行。

    调用链路:
        EventBus.publish(event)
        → WebSocketManager.broadcast(channel, event_type, data)
        → 所有订阅该频道的客户端
    """

    def __init__(self, max_connections: int = 10) -> None:
        self._max_connections = max_connections
        self._connections: dict[str, dict[str, Any]] = {}  # connection_id → {ws, channels}
        self._channel_callbacks: dict[
            str, Callable[[str, WebSocketManager], Awaitable[None] | None]
        ] = {}
        self._unsubscribe_callbacks: dict[
            str, Callable[[str, WebSocketManager], Awaitable[None] | None]
        ] = {}
        self._disconnect_callbacks: list[Callable[[str], Awaitable[None] | None]] = []

    def register_channel_callback(
        self,
        channel: str,
        callback: Callable[[str, WebSocketManager], Awaitable[None] | None],
    ) -> None:
        """注册频道订阅回调。callback(connection_id, ws_manager) 在客户端订阅时触发。"""
        self._channel_callbacks[channel] = callback

    def register_unsubscribe_callback(
        self,
        channel: str,
        callback: Callable[[str, WebSocketManager], Awaitable[None] | None],
    ) -> None:
        """注册频道退订回调。callback(connection_id, ws_manager) 在客户端退订时触发。

        与订阅回调对称：用于让按「活跃订阅者」管理的服务（如日志推送）
        在订阅者归零时释放资源。此前仅 unsubscribe 不触发任何回调，
        导致前端点「断开」后后端监听仍持续 tail。
        """
        self._unsubscribe_callbacks[channel] = callback

    def register_disconnect_callback(
        self, callback: Callable[[str], Awaitable[None] | None]
    ) -> None:
        """注册连接断开回调。callback(connection_id) 在客户端断开时触发。"""
        if callback not in self._disconnect_callbacks:
            self._disconnect_callbacks.append(callback)

    async def connect(self, connection_id: str, websocket: Any) -> bool:
        """接受 WebSocket 连接，自动订阅 chat 频道。

        Returns:
            bool: 是否成功连接（False 表示超过连接限制）。
        """
        if len(self._connections) >= self._max_connections:
            logger.warning(
                "WebSocket 连接数已达上限 (%d)，拒绝连接: %s", self._max_connections, connection_id
            )
            await websocket.close(code=4003, reason="Connection limit reached")
            return False
        await websocket.accept()
        self._connections[connection_id] = {"ws": websocket, "channels": {"chat"}}
        logger.info("WebSocket 连接: %s (总连接数: %d)", connection_id, len(self._connections))
        return True

    async def disconnect(self, connection_id: str) -> None:
        """断开连接，清理所有订阅。"""
        self._connections.pop(connection_id, None)
        # 触发断开连接回调
        for cb in self._disconnect_callbacks:
            try:
                result = cb(connection_id)
                if hasattr(result, "__await__"):
                    await result
            except Exception as e:
                logger.warning("断开回调异常: %s", e)
        logger.info("WebSocket 断开: %s (剩余连接: %d)", connection_id, len(self._connections))

    async def handle_message(self, connection_id: str, message: dict) -> None:
        """处理客户端消息。"""
        msg_type = message.get("type")
        if msg_type == "subscribe":
            channel = message.get("channel")
            if channel:
                await self.subscribe(connection_id, channel)
        elif msg_type == "unsubscribe":
            channel = message.get("channel")
            if channel:
                await self.unsubscribe(connection_id, channel)
        elif msg_type == "ping":
            await self.send_to(connection_id, "pong", {})

    async def subscribe(self, connection_id: str, channel: str) -> None:
        """订阅频道。"""
        if connection_id in self._connections:
            self._connections[connection_id]["channels"].add(channel)
            logger.debug("WebSocket 订阅: %s -> %s", connection_id, channel)
            # 触发频道订阅回调
            cb = self._channel_callbacks.get(channel)
            if cb:
                try:
                    result = cb(connection_id, self)
                    if hasattr(result, "__await__"):
                        await result
                except Exception as e:
                    logger.warning("频道回调异常 [%s]: %s", channel, e)

    async def unsubscribe(self, connection_id: str, channel: str) -> None:
        """退订频道。"""
        if connection_id in self._connections:
            self._connections[connection_id]["channels"].discard(channel)
            logger.debug("WebSocket 退订: %s -x- %s", connection_id, channel)
            # 触发频道退订回调（与订阅回调对称）
            cb = self._unsubscribe_callbacks.get(channel)
            if cb:
                try:
                    result = cb(connection_id, self)
                    if hasattr(result, "__await__"):
                        await result
                except Exception as e:
                    logger.warning("频道退订回调异常 [%s]: %s", channel, e)

    async def broadcast(self, channel: str, event_type: str, data: dict) -> None:
        """向指定频道的所有订阅者广播事件。"""
        message = json.dumps({"event": event_type, "channel": channel, "data": data})
        for conn_id, conn in list(self._connections.items()):
            if channel in conn["channels"]:
                try:
                    await conn["ws"].send_text(message)
                except Exception as e:
                    logger.error("Failed to broadcast to %s: %s", conn_id, e)
                    await self.disconnect(conn_id)

    async def send_to(self, connection_id: str, event_type: str, data: dict) -> None:
        """向指定连接发送事件。"""
        conn = self._connections.get(connection_id)
        if conn:
            try:
                await conn["ws"].send_text(json.dumps({"event": event_type, "data": data}))
            except Exception as e:
                logger.error("Failed to send to %s: %s", connection_id, e)
                await self.disconnect(connection_id)
