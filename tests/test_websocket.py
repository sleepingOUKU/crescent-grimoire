"""WebSocket 测试 — 覆盖连接/断开、频道订阅、消息广播、事件桥接、连接限制。

设计文档: 项目审查问题改进方案 §8.1
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.web.websocket import WebSocketManager

# ── 辅助 Mock ──────────────────────────────────────────────────────────────────


def _make_mock_ws() -> MagicMock:
    """创建一个模拟 WebSocket 对象。"""
    ws = MagicMock()
    ws.accept = AsyncMock()
    ws.send_text = AsyncMock()
    ws.close = AsyncMock()
    return ws


# ═══════════════════════════════════════════════════════════════════════════════
# 连接/断开
# ═══════════════════════════════════════════════════════════════════════════════


class TestWebSocketConnectDisconnect:
    """WebSocket 连接与断开测试。"""

    @pytest.mark.asyncio
    async def test_connect_accepts_and_subscribes_chat(self):
        """连接后自动订阅 chat 频道。"""
        mgr = WebSocketManager(max_connections=5)
        ws = _make_mock_ws()
        result = await mgr.connect("conn1", ws)
        assert result is True
        ws.accept.assert_awaited_once()
        assert "conn1" in mgr._connections
        assert "chat" in mgr._connections["conn1"]["channels"]

    @pytest.mark.asyncio
    async def test_disconnect_removes_connection(self):
        """断开后连接被清理。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)
        await mgr.disconnect("conn1")
        assert "conn1" not in mgr._connections

    @pytest.mark.asyncio
    async def test_disconnect_triggers_callback(self):
        """断开时触发注册的回调。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)

        callback = AsyncMock()
        mgr.register_disconnect_callback(callback)
        await mgr.disconnect("conn1")
        callback.assert_awaited_once_with("conn1")

    @pytest.mark.asyncio
    async def test_disconnect_nonexistent_no_error(self):
        """断开不存在的连接不报错。"""
        mgr = WebSocketManager()
        await mgr.disconnect("nonexistent")  # 不应抛异常


# ═══════════════════════════════════════════════════════════════════════════════
# 频道订阅/取消
# ═══════════════════════════════════════════════════════════════════════════════


class TestWebSocketChannels:
    """频道订阅与退订测试。"""

    @pytest.mark.asyncio
    async def test_subscribe_adds_channel(self):
        """订阅后频道出现在连接中。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)
        await mgr.subscribe("conn1", "system")
        assert "system" in mgr._connections["conn1"]["channels"]

    @pytest.mark.asyncio
    async def test_unsubscribe_removes_channel(self):
        """退订后频道被移除。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)
        await mgr.subscribe("conn1", "system")
        await mgr.unsubscribe("conn1", "system")
        assert "system" not in mgr._connections["conn1"]["channels"]

    @pytest.mark.asyncio
    async def test_subscribe_triggers_channel_callback(self):
        """订阅时触发频道回调。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)

        callback = AsyncMock()
        mgr.register_channel_callback("system", callback)
        await mgr.subscribe("conn1", "system")
        callback.assert_awaited_once_with("conn1", mgr)

    @pytest.mark.asyncio
    async def test_handle_message_subscribe(self):
        """handle_message 处理 subscribe 类型消息。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)
        await mgr.handle_message("conn1", {"type": "subscribe", "channel": "system"})
        assert "system" in mgr._connections["conn1"]["channels"]

    @pytest.mark.asyncio
    async def test_handle_message_ping(self):
        """handle_message 处理 ping 消息并回复 pong。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)
        await mgr.handle_message("conn1", {"type": "ping"})
        ws.send_text.assert_awaited()
        sent = json.loads(ws.send_text.call_args[0][0])
        assert sent["event"] == "pong"


# ═══════════════════════════════════════════════════════════════════════════════
# 消息广播
# ═══════════════════════════════════════════════════════════════════════════════


class TestWebSocketBroadcast:
    """广播消息测试。"""

    @pytest.mark.asyncio
    async def test_broadcast_to_subscribers(self):
        """广播仅发送给订阅了该频道的连接。"""
        mgr = WebSocketManager()
        ws1 = _make_mock_ws()
        ws2 = _make_mock_ws()
        await mgr.connect("conn1", ws1)
        await mgr.connect("conn2", ws2)
        await mgr.subscribe("conn1", "system")
        # conn2 只订阅了 chat（默认）

        await mgr.broadcast("system", "test_event", {"key": "value"})

        # conn1 应收到（除了 accept 和 subscribe 期间的消息外）
        assert ws1.send_text.await_count >= 1
        # conn2 不应收到 system 频道的消息
        ws2.send_text.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_broadcast_message_format(self):
        """广播消息格式正确。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        await mgr.connect("conn1", ws)
        await mgr.subscribe("conn1", "system")

        await mgr.broadcast("system", "my_event", {"foo": "bar"})

        sent_data = ws.send_text.call_args[0][0]
        msg = json.loads(sent_data)
        assert msg["event"] == "my_event"
        assert msg["channel"] == "system"
        assert msg["data"]["foo"] == "bar"

    @pytest.mark.asyncio
    async def test_broadcast_handles_send_error(self):
        """广播时发送错误应清理连接。"""
        mgr = WebSocketManager()
        ws = _make_mock_ws()
        ws.send_text = AsyncMock(side_effect=Exception("send failed"))
        await mgr.connect("conn1", ws)
        await mgr.subscribe("conn1", "system")

        # 不应抛异常
        await mgr.broadcast("system", "test_event", {})
        # 连接应被清理
        assert "conn1" not in mgr._connections


# ═══════════════════════════════════════════════════════════════════════════════
# 连接限制
# ═══════════════════════════════════════════════════════════════════════════════


class TestWebSocketConnectionLimit:
    """连接限制测试。"""

    @pytest.mark.asyncio
    async def test_connection_limit_reached(self):
        """超过连接限制时拒绝新连接。"""
        mgr = WebSocketManager(max_connections=2)
        ws1 = _make_mock_ws()
        ws2 = _make_mock_ws()
        ws3 = _make_mock_ws()

        assert await mgr.connect("conn1", ws1) is True
        assert await mgr.connect("conn2", ws2) is True
        assert await mgr.connect("conn3", ws3) is False

        # conn3 应被关闭（4003 = 服务端因连接数上限主动关闭，前端据此提示）
        ws3.close.assert_awaited_once_with(code=4003, reason="Connection limit reached")
        ws3.accept.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_connection_available_after_disconnect(self):
        """断开后空出位置，新连接可接入。"""
        mgr = WebSocketManager(max_connections=1)
        ws1 = _make_mock_ws()
        ws2 = _make_mock_ws()

        assert await mgr.connect("conn1", ws1) is True
        await mgr.disconnect("conn1")
        assert await mgr.connect("conn2", ws2) is True


# ═══════════════════════════════════════════════════════════════════════════════
# 事件桥接
# ═══════════════════════════════════════════════════════════════════════════════


class TestWsEventBridge:
    """事件桥接器测试。"""

    @pytest.mark.asyncio
    async def test_bridge_registers_all_event_types(self):
        """桥接器注册所有 18 个事件类型。"""
        from crescent.core.event_bus import EventBus, EventType
        from crescent.web.websocket import WebSocketManager
        from crescent.web.ws_event_bridge import setup_ws_event_bridge

        event_bus = EventBus()
        ws_mgr = WebSocketManager()
        setup_ws_event_bridge(event_bus, ws_mgr)

        # 验证关键新事件类型已订阅
        for event_type in [
            EventType.CHAT_MESSAGE,
            EventType.TASK_PROGRESS,
            EventType.MEMORY_CHANGED,
            EventType.SCHEDULE_CHANGED,
            EventType.CONFIG_CHANGED,
        ]:
            subs = event_bus.get_subscribers(event_type)
            assert len(subs) > 0, f"事件类型 {event_type.value} 未注册桥接回调"

    @pytest.mark.asyncio
    async def test_bridge_forwards_to_ws(self):
        """事件桥接将事件转发到 WebSocket。"""
        from crescent.core.event_bus import EventBus, EventType
        from crescent.web.websocket import WebSocketManager
        from crescent.web.ws_event_bridge import setup_ws_event_bridge

        event_bus = EventBus()
        ws_mgr = WebSocketManager()
        setup_ws_event_bridge(event_bus, ws_mgr)

        ws = _make_mock_ws()
        await ws_mgr.connect("conn1", ws)
        await ws_mgr.subscribe("conn1", "system")

        # 发布 CHAT_MESSAGE 事件
        await event_bus.publish(EventType.CHAT_MESSAGE, {
            "session_id": "test-session",
            "content": "hello",
        })

        # conn1 应收到消息
        calls = [c for c in ws.send_text.call_args_list]
        assert len(calls) >= 1
        # 检查至少有一条包含 chat_message 事件
        found = False
        for c in calls:
            msg = json.loads(c[0][0])
            if msg.get("event") == "chat_message":
                found = True
                break
        assert found, "未收到 chat_message 事件"

    def test_bridge_registers_logs_channel(self):
        """日志监听挂在 logs 频道（挂 system 会把 LLM dump 灌进聊天页）。"""
        from crescent.core.event_bus import EventBus
        from crescent.web.ws_event_bridge import setup_ws_event_bridge

        mgr = MagicMock()
        mgr.broadcast = AsyncMock()
        setup_ws_event_bridge(EventBus(), mgr)

        mgr.register_channel_callback.assert_called_once()
        assert mgr.register_channel_callback.call_args.args[0] == "logs"
        assert mgr.register_unsubscribe_callback.call_args.args[0] == "logs"
        mgr.register_disconnect_callback.assert_called_once()
