"""ChannelService 任务结果回投路由测试。

定时任务「指定渠道直推」时，触发消息的 metadata["pinned_channel"]=True；
任务完成回投必须仍投该渠道，不被当前活跃渠道抢走（否则结果会落在错误的地方）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from crescent.channels.service import ChannelService


class _Listener:
    def __init__(self, channel_type: str) -> None:
        self.channel_type = channel_type
        self.send_message = AsyncMock()


def _service(listeners, presence=None) -> ChannelService:
    lm = MagicMock()
    lm.get_channel_listeners.return_value = listeners
    storage = MagicMock()
    storage.get_presence = AsyncMock(return_value=presence)
    sm = MagicMock()
    sm.get_session_info = AsyncMock(return_value={"session_type": "general"})
    return ChannelService(
        session_manager=sm,
        config_manager=MagicMock(),
        event_bus=MagicMock(),
        listener_manager=lm,
        storage_manager=storage,
    )


def _data(source="qq", pinned=False, result="结果文本", session_id="s1") -> dict:
    return {
        "channel_type": source,
        "user_id": "u1",
        "session_id": session_id,
        "result": result,
        "metadata": {
            "source": source,
            "channel_metadata": {"pinned_channel": True} if pinned else {},
        },
    }


def _fresh_presence(channel="wechat") -> dict:
    return {"current_channel": channel, "last_seen_at": datetime.now().isoformat()}


class TestTaskResultRouting:
    async def test_result_routes_to_active_channel(self) -> None:
        """普通任务（未 pin）：结果跟当前活跃端走。"""
        qq, wechat = _Listener("qq"), _Listener("wechat")
        svc = _service([qq, wechat], presence=_fresh_presence())
        await svc._on_task_completed(_data(source="qq"))

        wechat.send_message.assert_awaited_once()
        qq.send_message.assert_not_awaited()

    async def test_pinned_result_stays_on_source_channel(self) -> None:
        """定时任务指定渠道直推：回投仍投来源渠道，不被活跃端覆盖。"""
        qq, wechat = _Listener("qq"), _Listener("wechat")
        svc = _service([qq, wechat], presence=_fresh_presence())
        await svc._on_task_completed(_data(source="qq", pinned=True))

        qq.send_message.assert_awaited_once()
        wechat.send_message.assert_not_awaited()
        sent = qq.send_message.call_args.args[0]
        assert sent.content == "结果文本"
        assert sent.response_type == "task_result"

    async def test_stale_presence_falls_back_to_source_channel(self) -> None:
        stale = (datetime.now() - timedelta(minutes=30)).isoformat()
        qq, wechat = _Listener("qq"), _Listener("wechat")
        svc = _service([qq, wechat], presence={"current_channel": "wechat", "last_seen_at": stale})
        await svc._on_task_completed(_data(source="qq"))

        qq.send_message.assert_awaited_once()
        wechat.send_message.assert_not_awaited()

    async def test_web_source_is_not_pushed(self) -> None:
        web = _Listener("web")
        svc = _service([web], presence=_fresh_presence())
        await svc._on_task_completed(_data(source="web"))

        web.send_message.assert_not_awaited()

    async def test_empty_result_is_ignored(self) -> None:
        qq = _Listener("qq")
        svc = _service([qq], presence=_fresh_presence())
        await svc._on_task_completed(_data(source="qq", result=""))

        qq.send_message.assert_not_awaited()
