"""NotificationManager 通用投递测试。

核心断言：核心层只按解析出的 target_channel 找到对应插件的
通用 send_message，绝不在代码里对 web/qq/wechat 等做 if/else 特判。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.core.event_bus import EventBus, EventType
from crescent.io.notification_manager import NotificationManager
from crescent.models.message import ChannelResponse
from crescent.models.process import ProcessResult


class FakeListener:
    """模拟一个渠道监听器，记录收到的响应。"""

    def __init__(self, channel_type: str, name: str = "L") -> None:
        self.channel_type = channel_type
        self.name = name
        self.sent: list[ChannelResponse] = []

    async def send_message(self, response: ChannelResponse) -> None:
        self.sent.append(response)


class FakeListenerManager:
    def __init__(self, listeners) -> None:
        self._listeners = listeners

    def get_channel_listeners(self):
        return self._listeners


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


def _make_nm(*listeners) -> tuple[NotificationManager, list[FakeListener]]:
    lm = FakeListenerManager(list(listeners))
    return NotificationManager(lm, EventBus()), listeners


def _result() -> ProcessResult:
    return ProcessResult(type="chat", content="你好", task_id="t1")


class TestNotifyRouting:
    async def test_routes_to_web(self, bus: EventBus) -> None:
        web = FakeListener("web")
        nm, _ = _make_nm(web)
        await nm.notify(_result(), source="web", user_id="u1", session_id="s1", target_channel="web")
        assert len(web.sent) == 1
        assert web.sent[0].content == "你好"

    async def test_routes_to_wechat_with_account(self, bus: EventBus) -> None:
        web = FakeListener("web")
        wechat = FakeListener("wechat")
        nm, _ = _make_nm(web, wechat)
        await nm.notify(
            _result(), source="wechat", user_id="u1", session_id="s1",
            target_channel="wechat", account_id="acc-7",
        )
        # 只有 wechat 收到，web 不重复收（web 只走 WS 广播）
        assert len(wechat.sent) == 1
        assert len(web.sent) == 0
        assert wechat.sent[0].account_id == "acc-7"

    async def test_routes_by_target_not_source(self, bus: EventBus) -> None:
        web = FakeListener("web")
        qq = FakeListener("qq")
        nm, _ = _make_nm(web, qq)
        # 来源 web，但目标解析为 qq
        await nm.notify(
            _result(), source="web", user_id="u1", session_id="s1", target_channel="qq",
        )
        assert len(qq.sent) == 1
        assert qq.sent[0].channel_type == "qq"  # response.channel_type = 实际投递渠道

    async def test_generic_channel_unknown_to_core(self, bus: EventBus) -> None:
        """核心层不认识 telegram，但只要插件实现了通用 send_message 就能投递。"""
        tele = FakeListener("telegram")
        nm, _ = _make_nm(tele)
        await nm.notify(
            _result(), source="telegram", user_id="u1", session_id="s1",
            target_channel="telegram", account_id="bot-x",
        )
        assert len(tele.sent) == 1
        assert tele.sent[0].account_id == "bot-x"

    async def test_fallback_source_when_no_target(self, bus: EventBus) -> None:
        web = FakeListener("web")
        nm, _ = _make_nm(web)
        # 未指定 target_channel，回落到 source
        await nm.notify(_result(), source="web", user_id="u1", session_id="s1")
        assert len(web.sent) == 1

    async def test_broadcast_ws_always(self, bus: EventBus) -> None:
        """无论投到哪个 IM 渠道，WebSocket 广播始终发生（Web 前端可达）。"""
        captured: list = []

        class _Bus(EventBus):
            async def publish(self, t, d):
                captured.append((t, d))

        web = FakeListener("web")
        wechat = FakeListener("wechat")
        lm = FakeListenerManager([web, wechat])
        nm = NotificationManager(lm, _Bus())
        await nm.notify(
            _result(), source="wechat", user_id="u1", session_id="s1",
            target_channel="wechat", account_id="acc-1",
        )
        ws_events = [c for c in captured if c[0] == EventType.SYSTEM_NOTIFICATION]
        assert ws_events, "WebSocket 广播应当始终发生"
        assert ws_events[0][1]["data"]["content"] == "你好"
