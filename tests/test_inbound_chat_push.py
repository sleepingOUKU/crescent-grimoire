"""IM 入站消息实时推送 Web 的回归测试。

修复前：QQ/微信等渠道收到消息后，ChannelService 只调用 SessionManager，
全程不发布任何被 WebSocket 桥接的事件（EventType.CHAT_MESSAGE 只有订阅方，
没有发布方），Web 页面要等该会话任务 TASK_COMPLETED 才被动刷新，
表现为「IM 端发消息后必须刷新页面才看得到」。

修复后：_on_inbound 在 SessionManager 解析出 session_id 之后发布 CHAT_MESSAGE，
经 ws_event_bridge 广播到 system 频道，由前端实时刷新消息列表。
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

from crescent.channels.service import ChannelService
from crescent.core.event_bus import EventBus, EventType
from crescent.models.message import ChannelMessage
from crescent.models.process import ProcessResult
from crescent.web.websocket import WebSocketManager
from crescent.web.ws_event_bridge import setup_ws_event_bridge


def _message() -> ChannelMessage:
    return ChannelMessage(
        channel_type="qq",
        user_id="default",
        session_id="",  # 入站时为空，由 SessionManager 解析最终会话
        content="你好呀",
        workspace_id="general",
        metadata={"qq_msg_type": "c2c"},
    )


def _service(session_manager: MagicMock, event_bus: EventBus) -> ChannelService:
    config_manager = MagicMock()
    config_manager.get.return_value = {}
    listener_manager = MagicMock()
    listener_manager.get_channel_listeners.return_value = []
    return ChannelService(
        session_manager=session_manager,
        config_manager=config_manager,
        event_bus=event_bus,
        listener_manager=listener_manager,
    )


def _session_manager(session_id: str, result: ProcessResult) -> MagicMock:
    """模拟 SessionManager：process_input 会回填 message.session_id。"""
    sm = MagicMock()

    async def process_input(message: ChannelMessage) -> ProcessResult:
        message.session_id = session_id
        return result

    sm.process_input = AsyncMock(side_effect=process_input)
    return sm


def _capture(event_bus: EventBus) -> list[dict | None]:
    captured: list[dict | None] = []
    event_bus.subscribe(EventType.CHAT_MESSAGE, lambda data: captured.append(data))
    return captured


class TestInboundPublishesChatMessage:
    """入站即发布 CHAT_MESSAGE，两种结果分支都不能漏。"""

    async def test_task_submitted_publishes_resolved_session(self) -> None:
        event_bus = EventBus()
        captured = _capture(event_bus)
        service = _service(
            _session_manager(
                "general_main", ProcessResult(type="task_submitted", task_id="t1")
            ),
            event_bus,
        )

        await service._on_inbound(_message())

        assert len(captured) == 1
        data = captured[0] or {}
        assert data["session_id"] == "general_main"
        assert data["channel_type"] == "qq"
        assert data["role"] == "user"
        assert data["content"] == "你好呀"
        assert data["message_type"] == "user_text"

    async def test_non_task_result_publishes_channel_session(self) -> None:
        """渠道专属会话（is_general_assistant=false）与非任务结果同样要推送。"""
        event_bus = EventBus()
        captured = _capture(event_bus)
        service = _service(
            _session_manager("channel_qq", ProcessResult(type="chat", content="好的")),
            event_bus,
        )

        message = _message()
        await service._on_inbound(message)

        assert (captured[0] or {})["session_id"] == "channel_qq"
        # 既有行为不变：配置仍被注入 metadata
        assert message.metadata["is_general_assistant"] is True

    async def test_reaches_websocket_system_channel(self) -> None:
        """端到端：入站消息 → CHAT_MESSAGE → system 频道广播。"""
        event_bus = EventBus()
        ws_manager = WebSocketManager()
        setup_ws_event_bridge(event_bus, ws_manager)

        ws = MagicMock()
        ws.accept = AsyncMock()
        ws.send_text = AsyncMock()
        await ws_manager.connect("conn1", ws)
        await ws_manager.subscribe("conn1", "system")

        service = _service(
            _session_manager(
                "general_main", ProcessResult(type="task_submitted", task_id="t1")
            ),
            event_bus,
        )
        await service._on_inbound(_message())

        events = [json.loads(call.args[0])["event"] for call in ws.send_text.call_args_list]
        assert "chat_message" in events
