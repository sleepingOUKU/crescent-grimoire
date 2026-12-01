"""SchedulerAgent 触发与投递契约测试。

定时任务与主动聊天统一为「system 指令 + agent_loop」后：
  1. auto 模式经 Presence 解析目标渠道（用户最近活跃端优先）；
  2. 指定具体渠道时直推该渠道，不受活跃状态覆盖；
  3. 触发只把指令交给 SessionManager（process_input），消息由 agent_loop 生成、
     任务完成后由 ChannelService 回投——本类不再自己调 NotificationManager
     （否则会额外推一条「任务已提交」）；
  4. metadata["pinned_channel"] 把「指定渠道」语义传给回投路径，避免回投时被
     当前活跃渠道覆盖。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.io.scheduler_agent import SchedulerAgent, _is_pinned_target
from crescent.models.message import ChannelMessage
from crescent.models.schedule import ScheduledTask


def _sch(presence=None) -> tuple[SchedulerAgent, MagicMock]:
    storage = MagicMock()
    storage.get_presence = AsyncMock(return_value=presence)
    storage.get_scheduled_tasks = AsyncMock(return_value=[])
    storage.save_scheduled_task = AsyncMock()
    storage.delete_scheduled_task = AsyncMock()

    sm = MagicMock()
    sm.process_input = AsyncMock()

    sch = SchedulerAgent(
        session_manager=sm,
        storage_manager=storage,
    )
    return sch, sm


def _task(user_id="u1", target_channel="auto") -> ScheduledTask:
    return ScheduledTask(
        schedule_id="s1", name="t", task_type="recurring",
        instruction="做点事", user_id=user_id, target_channel=target_channel,
    )


def _sent(sm: MagicMock) -> ChannelMessage:
    return sm.process_input.call_args.args[0]


class TestSchedulerTriggerMessage:
    async def test_fresh_presence_routes_to_active_channel(self) -> None:
        """auto 模式：新鲜活跃 Presence → 交给当前活跃渠道。"""
        presence = {
            "current_channel": "wechat",
            "last_seen_at": datetime.now().isoformat(),
            "current_account_id": "acc-2",
        }
        sch, sm = _sch(presence=presence)
        await sch._on_trigger(_task())

        sent = _sent(sm)
        assert sent.channel_type == "wechat"
        assert sent.message_type == "scheduled_trigger"
        assert sent.content == "做点事"
        # auto 不是「指定渠道」，回投时允许按活跃端路由
        assert sent.metadata["pinned_channel"] is False
        sm.process_input.assert_awaited_once()

    async def test_stale_presence_falls_back_for_auto(self) -> None:
        stale = (datetime.now() - timedelta(minutes=30)).isoformat()
        presence = {"current_channel": "wechat", "last_seen_at": stale}
        sch, sm = _sch(presence=presence)
        await sch._on_trigger(_task())

        sent = _sent(sm)
        assert sent.channel_type == "web"
        assert sent.metadata["pinned_channel"] is False

    async def test_explicit_channel_pins_target(self) -> None:
        """指定渠道直推：即便 Presence 新鲜也不被活跃渠道覆盖，并标记 pinned。"""
        presence = {
            "current_channel": "wechat",
            "last_seen_at": datetime.now().isoformat(),
            "current_account_id": "acc-2",
            "channel_user_ids": {"qq": "qq_sender_1"},
        }
        sch, sm = _sch(presence=presence)
        await sch._on_trigger(_task(target_channel="qq"))

        sent = _sent(sm)
        assert sent.channel_type == "qq"
        assert sent.metadata["pinned_channel"] is True

    async def test_auto_without_presence_falls_to_web(self) -> None:
        """auto 模式且无任何 Presence → 回退 web。"""
        sch, sm = _sch(presence=None)
        await sch._on_trigger(_task())

        sent = _sent(sm)
        assert sent.channel_type == "web"
        assert sent.metadata["pinned_channel"] is False

    async def test_no_self_notify_dependency(self) -> None:
        """投递交给任务回投：不再持有 notification_manager。"""
        sch, _ = _sch()
        assert not hasattr(sch, "_notification_manager")


class TestIsPinnedTarget:
    @pytest.mark.parametrize(
        ("target", "expected"),
        [("auto", False), ("", False), (None, False), ("  ", False),
         (" auto ", False), ("qq", True), ("wechat", True)],
    )
    def test_is_pinned_target(self, target, expected) -> None:
        assert _is_pinned_target(target) is expected
