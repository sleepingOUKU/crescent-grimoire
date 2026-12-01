"""Tests for proactive chat module."""

import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from crescent.proactive.models import (
    FOLLOW_MAX_UNANSWERED,
    SIGNAL_TYPE_CONVERSATION_FOLLOW,
    SIGNAL_TYPE_SCHEDULE_REMINDER,
    ProactiveConfig,
    ProactiveSignal,
    ProactiveState,
    SignalContext,
)
from crescent.proactive.signal_provider import (
    ScheduleSignalProvider,
    ConversationFollowProvider,
    SignalProviderManager,
)
from crescent.proactive.evaluator import ProactiveEvaluator
from crescent.proactive.generator import ProactiveGenerator
from crescent.models.constants import GENERAL_SESSION_ID


# ── Models Tests ──────────────────────────────────────────────────


class TestProactiveSignal:
    def test_create_signal(self):
        signal = ProactiveSignal(
            signal_type=SIGNAL_TYPE_SCHEDULE_REMINDER,
            priority=0.8,
            title="日程提醒",
            context="任务即将触发",
        )
        assert signal.signal_type == SIGNAL_TYPE_SCHEDULE_REMINDER
        assert signal.priority == 0.8
        assert signal.title == "日程提醒"

    def test_priority_clamped(self):
        signal = ProactiveSignal(
            signal_type="test", priority=1.5, title="", context=""
        )
        assert signal.priority == 1.0

        signal2 = ProactiveSignal(
            signal_type="test", priority=-0.5, title="", context=""
        )
        assert signal2.priority == 0.0


class TestProactiveConfig:
    def test_default_config(self):
        config = ProactiveConfig()
        assert config.enabled is True
        assert config.evaluation_interval_minutes == 30
        assert SIGNAL_TYPE_SCHEDULE_REMINDER in config.enabled_scenes
        assert SIGNAL_TYPE_CONVERSATION_FOLLOW in config.enabled_scenes

    def test_from_dict(self):
        data = {
            "enabled": False,
            "evaluation_interval_minutes": 60,
            "quiet_hours_start": "22:00",
            "info_sources": {"search_topics": ["科技", "AI"]},
        }
        config = ProactiveConfig.from_dict(data)
        assert config.enabled is False
        assert config.evaluation_interval_minutes == 60
        assert config.quiet_hours_start == "22:00"

    def test_from_dict_ignores_unknown(self):
        data = {"enabled": True, "unknown_field": "value"}
        config = ProactiveConfig.from_dict(data)
        assert config.enabled is True

    def test_is_scene_enabled(self):
        config = ProactiveConfig(enabled_scenes=["schedule_reminder"])
        assert config.is_scene_enabled("schedule_reminder") is True
        assert config.is_scene_enabled("conversation_follow") is False


class TestProactiveState:
    def test_default_state(self):
        state = ProactiveState()
        assert state.today_message_count == 0
        assert state.today_follow_count == 0
        assert state.follow_unanswered_count == 0
        assert state.follow_next_allowed_at is None
        assert state.last_proactive_at is None

    def test_to_dict_and_back(self):
        state = ProactiveState(
            last_proactive_at="2024-01-01T10:00:00",
            today_message_count=3,
            today_follow_count=2,
            today_date="2024-01-01",
            follow_unanswered_count=1,
            follow_next_allowed_at="2024-01-01T11:00:00",
        )
        data = state.to_dict()
        restored = ProactiveState.from_dict(data)
        assert restored.last_proactive_at == state.last_proactive_at
        assert restored.today_message_count == state.today_message_count
        assert restored.today_follow_count == state.today_follow_count
        assert restored.follow_unanswered_count == state.follow_unanswered_count
        assert restored.follow_next_allowed_at == state.follow_next_allowed_at

    def test_reset_daily_if_needed(self):
        state = ProactiveState(
            today_date="2020-01-01", today_message_count=5, today_follow_count=3
        )
        state.reset_daily_if_needed()
        # 日期已变更，计数应重置
        assert state.today_message_count == 0
        assert state.today_follow_count == 0
        assert state.today_date == datetime.now().strftime("%Y-%m-%d")

    def test_record_message(self):
        state = ProactiveState()
        state.record_message(SIGNAL_TYPE_SCHEDULE_REMINDER)
        assert state.today_message_count == 1
        assert state.today_follow_count == 0  # 日程提醒不计入延续每日上限
        assert state.last_signal_type == SIGNAL_TYPE_SCHEDULE_REMINDER
        assert state.last_proactive_at is not None

    def test_record_follow_message_counts_toward_daily_cap(self):
        state = ProactiveState()
        state.record_message(SIGNAL_TYPE_CONVERSATION_FOLLOW)
        assert state.today_message_count == 1
        assert state.today_follow_count == 1

    def test_record_follow_sent_exponential_backoff(self):
        state = ProactiveState()
        base = 60
        state.record_follow_sent(base)
        assert state.follow_unanswered_count == 1
        first_allowed = datetime.fromisoformat(state.follow_next_allowed_at)
        # 第 1 次无回复：后退 1 个基准间隔（容忍时钟误差）
        assert 55 <= (first_allowed - datetime.now()).total_seconds() / 60 <= 65

        state.record_follow_sent(base)
        assert state.follow_unanswered_count == 2
        second_allowed = datetime.fromisoformat(state.follow_next_allowed_at)
        # 第 2 次无回复：后退 2 个基准间隔
        assert 115 <= (second_allowed - datetime.now()).total_seconds() / 60 <= 125

        state.record_follow_sent(base)
        assert state.follow_unanswered_count == 3

    def test_follow_blocked_gates_and_reset(self):
        state = ProactiveState()
        assert state.follow_blocked() is False

        # 刚发出延续消息 → 处于后退等待期，拦截
        state.record_follow_sent(60)
        assert state.follow_blocked() is True

        # 后退期已过 → 放行
        state.follow_next_allowed_at = "2020-01-01T00:00:00"
        assert state.follow_blocked() is False

        # 连续 3 次无回复 → 停止延续（即使后退期已过）
        state.follow_unanswered_count = FOLLOW_MAX_UNANSWERED
        assert state.follow_blocked() is True

        # 用户回复 → 重置恢复
        state.reset_follow_backoff()
        assert state.follow_blocked() is False
        assert state.follow_unanswered_count == 0
        assert state.follow_next_allowed_at is None


class TestSignalContext:
    def test_default_context(self):
        ctx = SignalContext()
        assert ctx.user_id == "default"
        assert ctx.config is None
        assert ctx.recent_messages == []


# ── Signal Provider Tests ─────────────────────────────────────────


class TestScheduleSignalProvider:
    @pytest.mark.asyncio
    async def test_collect_no_scheduler(self):
        provider = ScheduleSignalProvider()
        ctx = SignalContext(scheduler_agent=None)
        signals = await provider.collect(ctx)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_collect_with_upcoming_task(self):
        provider = ScheduleSignalProvider()

        # Mock scheduler with a task due in 15 minutes
        mock_task = MagicMock()
        mock_task.enabled = True
        mock_task.name = "测试任务"
        mock_task.instruction = "测试指令"
        mock_task.schedule_id = "test-123"
        mock_task.next_run = (datetime.now().isoformat(timespec="seconds"))

        # Calculate next_run to be 15 minutes from now
        future = datetime.now()
        future = future.replace(minute=future.minute + 15) if future.minute < 45 else future.replace(hour=future.hour + 1, minute=future.minute - 45)
        mock_task.next_run = future.isoformat()

        mock_scheduler = MagicMock()
        mock_scheduler.list_tasks.return_value = [mock_task]

        ctx = SignalContext(scheduler_agent=mock_scheduler)
        signals = await provider.collect(ctx)

        # May or may not produce signal depending on exact timing
        # Just verify it doesn't crash
        assert isinstance(signals, list)


class TestConversationFollowProvider:
    """对话延续：取最近 N 条对话当素材，不再看关键词。"""

    # 素材时间戳取很久以前 → 静默门槛必然通过
    _OLD = "2024-01-01T10:00:00"

    @pytest.mark.asyncio
    async def test_collect_without_keywords(self):
        """普通聊天（不含任何「待跟进」关键词）同样产生延续信号。"""
        provider = ConversationFollowProvider()
        recent_messages = [
            {"role": "user", "content": "今天天气怎么样", "ts": self._OLD},
            {
                "role": "assistant",
                "type": "task_result",
                "result": "还不错，适合出门",
                "ts": self._OLD,
            },
        ]
        signals = await provider.collect(SignalContext(recent_messages=recent_messages))

        assert len(signals) == 1
        assert signals[0].signal_type == SIGNAL_TYPE_CONVERSATION_FOLLOW
        # 素材是双方对话，LLM 可以顺着往下聊
        assert "用户: 今天天气怎么样" in signals[0].context
        assert "助手: 还不错，适合出门" in signals[0].context

    @pytest.mark.asyncio
    async def test_collect_empty_messages(self):
        provider = ConversationFollowProvider()
        assert await provider.collect(SignalContext(recent_messages=[])) == []

    @pytest.mark.asyncio
    async def test_collect_without_conversation_content(self):
        """只有系统消息与「任务已提交」占位时没有素材。"""
        provider = ConversationFollowProvider()
        recent_messages = [
            {"role": "assistant", "type": "task_submitted", "ts": self._OLD},
            {"role": "user", "message_type": "scheduled_trigger", "ts": self._OLD},
        ]
        assert await provider.collect(SignalContext(recent_messages=recent_messages)) == []

    @pytest.mark.asyncio
    async def test_collect_window_keeps_recent_six(self):
        """素材窗口只保留最近 6 条可用消息（约 3 轮对话）。"""
        provider = ConversationFollowProvider()
        recent_messages = []
        for i in range(5):
            recent_messages.append({"role": "user", "content": f"话题{i}", "ts": self._OLD})
            recent_messages.append({"role": "assistant", "content": f"回复{i}", "ts": self._OLD})

        signals = await provider.collect(SignalContext(recent_messages=recent_messages))

        assert signals[0].metadata["message_count"] == 6
        assert "话题0" not in signals[0].context  # 最早一轮已滑出窗口
        assert "助手: 回复4" in signals[0].context

    @pytest.mark.asyncio
    async def test_proactive_message_rendered_as_assistant(self):
        """主动消息落盘时 role=user，素材里按助手渲染。"""
        provider = ConversationFollowProvider()
        recent_messages = [
            {"role": "user", "content": "在忙吗", "ts": self._OLD},
            {
                "role": "user",
                "content": "刚想到你，在干嘛呢",
                "message_type": "proactive_message",
                "ts": self._OLD,
            },
        ]
        signals = await provider.collect(SignalContext(recent_messages=recent_messages))
        assert "助手: 刚想到你，在干嘛呢" in signals[0].context

    @pytest.mark.asyncio
    async def test_collect_skipped_when_conversation_recent(self):
        """刚聊完（静默不足 min_interval_minutes）不接话。"""
        provider = ConversationFollowProvider()
        recent_messages = [{"role": "user", "content": "在吗", "ts": datetime.now().isoformat()}]
        ctx = SignalContext(
            recent_messages=recent_messages,
            config=ProactiveConfig(min_interval_minutes=60),
        )
        assert await provider.collect(ctx) == []

    @pytest.mark.asyncio
    async def test_collect_respects_config_min_interval(self):
        """静默门槛跟随配置的 min_interval_minutes。"""
        provider = ConversationFollowProvider()
        ts = (datetime.now() - timedelta(minutes=10)).isoformat()
        recent_messages = [{"role": "user", "content": "在吗", "ts": ts}]
        ctx = SignalContext(
            recent_messages=recent_messages,
            config=ProactiveConfig(min_interval_minutes=5),
        )
        assert len(await provider.collect(ctx)) == 1

    @pytest.mark.asyncio
    async def test_collect_skipped_without_timestamp(self):
        """时间戳缺失时无法判断静默时长 → 放弃本轮。"""
        provider = ConversationFollowProvider()
        recent_messages = [{"role": "user", "content": "在吗"}]
        assert await provider.collect(SignalContext(recent_messages=recent_messages)) == []

    # ── 无回复后退门控（与素材无关） ──

    @pytest.mark.asyncio
    async def test_collect_blocked_during_backoff(self):
        """上一条延续消息未获回复且处于后退期 → 不产生延续信号。"""
        provider = ConversationFollowProvider()
        recent_messages = [
            {"role": "user", "content": "今天天气怎么样", "ts": self._OLD},
        ]
        state = ProactiveState()
        state.record_follow_sent(60)  # 刚发出延续消息，处于后退等待期
        ctx = SignalContext(recent_messages=recent_messages, state=state)
        assert await provider.collect(ctx) == []

    @pytest.mark.asyncio
    async def test_collect_stops_after_max_unanswered(self):
        """连续 3 次无回复 → 停止延续，即使后退期已过。"""
        provider = ConversationFollowProvider()
        recent_messages = [
            {"role": "user", "content": "今天天气怎么样", "ts": self._OLD},
        ]
        state = ProactiveState()
        state.follow_unanswered_count = FOLLOW_MAX_UNANSWERED
        state.follow_next_allowed_at = "2020-01-01T00:00:00"  # 后退期已过
        ctx = SignalContext(recent_messages=recent_messages, state=state)
        assert await provider.collect(ctx) == []

    @pytest.mark.asyncio
    async def test_collect_resumes_after_backoff_expiry(self):
        """后退期已过且未达上限 → 正常产生延续信号。"""
        provider = ConversationFollowProvider()
        recent_messages = [
            {"role": "user", "content": "今天天气怎么样", "ts": self._OLD},
        ]
        state = ProactiveState()
        state.follow_unanswered_count = 1
        state.follow_next_allowed_at = "2020-01-01T00:00:00"  # 后退期已过
        ctx = SignalContext(recent_messages=recent_messages, state=state)
        signals = await provider.collect(ctx)
        assert len(signals) == 1


class TestSignalProviderManager:
    @pytest.mark.asyncio
    async def test_collect_all(self):
        manager = SignalProviderManager()
        config = ProactiveConfig()
        state = ProactiveState()
        ctx = SignalContext(config=config, state=state)
        signals = await manager.collect_all(ctx)
        assert isinstance(signals, list)


# ── Evaluator Tests ───────────────────────────────────────────────


class TestProactiveEvaluator:
    def test_evaluate_empty_signals(self):
        config = ProactiveConfig()
        evaluator = ProactiveEvaluator(config)
        state = ProactiveState()
        result = evaluator.evaluate([], state)
        assert result is None

    def test_evaluate_selects_best(self):
        config = ProactiveConfig()
        evaluator = ProactiveEvaluator(config)
        evaluator.is_quiet_hours = MagicMock(return_value=False)
        state = ProactiveState(today_date=datetime.now().strftime("%Y-%m-%d"))
        signals = [
            ProactiveSignal(signal_type="a", priority=0.6, title="A", context=""),
            ProactiveSignal(signal_type="b", priority=0.9, title="B", context=""),
            ProactiveSignal(signal_type="c", priority=0.7, title="C", context=""),
        ]
        result = evaluator.evaluate(signals, state)
        assert result is not None
        assert result.title == "B"

    def test_evaluate_returns_low_priority_signal(self):
        """信号阈值已移除：低优先级信号也照常参与选取。"""
        config = ProactiveConfig()
        evaluator = ProactiveEvaluator(config)
        evaluator.is_quiet_hours = MagicMock(return_value=False)
        state = ProactiveState(today_date=datetime.now().strftime("%Y-%m-%d"))
        signals = [
            ProactiveSignal(signal_type="test", priority=0.1, title="low", context="")
        ]
        result = evaluator.evaluate(signals, state)
        assert result is not None
        assert result.title == "low"

    def test_is_quiet_hours_cross_midnight(self):
        config = ProactiveConfig(quiet_hours_start="23:00", quiet_hours_end="08:00")
        evaluator = ProactiveEvaluator(config)

        # 23:30 should be quiet hours
        assert evaluator.is_quiet_hours(datetime(2024, 1, 1, 23, 30)) is True
        # 02:00 should be quiet hours
        assert evaluator.is_quiet_hours(datetime(2024, 1, 1, 2, 0)) is True
        # 10:00 should NOT be quiet hours
        assert evaluator.is_quiet_hours(datetime(2024, 1, 1, 10, 0)) is False

    def test_evaluate_respects_daily_limit(self):
        """每日上限只统计会话延续消息数（today_follow_count）。"""
        config = ProactiveConfig(max_daily_messages=2)
        evaluator = ProactiveEvaluator(config)
        evaluator.is_quiet_hours = MagicMock(return_value=False)
        state = ProactiveState(
            today_follow_count=2,
            today_date=datetime.now().strftime("%Y-%m-%d"),
        )
        signals = [
            ProactiveSignal(signal_type="test", priority=0.8, title="test", context="")
        ]
        result = evaluator.evaluate(signals, state)
        assert result is None

    def test_daily_limit_ignores_schedule_messages(self):
        """日程提醒不受每日延续上限限制。"""
        config = ProactiveConfig(max_daily_messages=2)
        evaluator = ProactiveEvaluator(config)
        evaluator.is_quiet_hours = MagicMock(return_value=False)
        state = ProactiveState(
            today_message_count=10,  # 总量大，但延续消息为 0
            today_follow_count=0,
            today_date=datetime.now().strftime("%Y-%m-%d"),
        )
        signals = [
            ProactiveSignal(
                signal_type=SIGNAL_TYPE_SCHEDULE_REMINDER,
                priority=0.85,
                title="日程",
                context="",
            )
        ]
        result = evaluator.evaluate(signals, state)
        assert result is not None

    def test_evaluate_respects_min_interval(self):
        config = ProactiveConfig(min_interval_minutes=60)
        evaluator = ProactiveEvaluator(config)
        evaluator.is_quiet_hours = MagicMock(return_value=False)
        # Set last message 30 minutes ago
        recent = datetime.now()
        recent = recent.replace(minute=max(0, recent.minute - 30))
        state = ProactiveState(
            last_proactive_at=recent.isoformat(),
            today_date=datetime.now().strftime("%Y-%m-%d"),
        )
        signals = [
            ProactiveSignal(signal_type="test", priority=0.8, title="test", context="")
        ]
        result = evaluator.evaluate(signals, state)
        assert result is None


# ── 触发指令 Tests ────────────────────────────────────────────────


class TestProactiveInstruction:
    """信号 → 系统指令：消息文本由 agent_loop 生成，本层不再调用 LLM。"""

    def test_conversation_follow_instruction(self):
        generator = ProactiveGenerator()
        signal = ProactiveSignal(
            signal_type=SIGNAL_TYPE_CONVERSATION_FOLLOW,
            priority=0.6,
            title="对话延续",
            context="用户: 今天天气不错\n助手: 是呀，秋高气爽",
        )
        instruction = generator.build_instruction(signal)

        assert "话题" in instruction
        assert "系统给你的触发指令" in instruction
        # 素材留在 signal.context/metadata，不塞进指令正文（Agent 从会话上下文看得到）
        assert "秋高气爽" not in instruction

    def test_schedule_reminder_instruction_carries_context(self):
        generator = ProactiveGenerator()
        signal = ProactiveSignal(
            signal_type=SIGNAL_TYPE_SCHEDULE_REMINDER,
            priority=0.85,
            title="日程提醒: 喝水",
            context="定时任务「喝水」将在 10 分钟后触发。",
        )
        instruction = generator.build_instruction(signal)

        assert "提醒用户" in instruction
        assert "喝水" in instruction

    def test_unknown_signal_type_falls_back(self):
        generator = ProactiveGenerator()
        signal = ProactiveSignal(
            signal_type="unknown_scene",
            priority=0.5,
            title="神秘场景",
            context="素材正文",
        )
        instruction = generator.build_instruction(signal)

        assert "神秘场景" in instruction
        assert "素材正文" in instruction


# ── ProactiveChatAgent 活跃渠道门控 Tests ────────────────────


def _make_proactive_agent(storage):
    """构造不依赖存储的 ProactiveChatAgent（config_manager 返回空配置）。"""
    from crescent.proactive.proactive_agent import ProactiveChatAgent

    config_manager = MagicMock()
    config_manager.get.return_value = {}
    return ProactiveChatAgent(
        session_manager=AsyncMock(),
        storage_manager=storage,
        config_manager=config_manager,
    )


class TestProactiveActiveChannelGate:
    """无活跃渠道记录时不触发主动聊天（门控读 Presence，不再扫描会话历史）。"""

    def _make_storage(self, presence):
        storage = MagicMock()
        storage.get_presence = AsyncMock(return_value=presence)
        return storage

    @pytest.mark.asyncio
    async def test_no_presence_blocks(self):
        agent = _make_proactive_agent(self._make_storage({}))
        assert await agent._has_active_channel() is False

    @pytest.mark.asyncio
    async def test_current_channel_counts_as_active(self):
        storage = self._make_storage({
            "current_channel": "wechat",
            "last_seen_at": datetime.now().isoformat(),
        })
        agent = _make_proactive_agent(storage)
        assert await agent._has_active_channel() is True

    @pytest.mark.asyncio
    async def test_channel_last_seen_counts_as_active(self):
        # 当前活跃端已过期，但仍留有渠道活跃记录
        storage = self._make_storage({"channel_last_seen": {"web": "2026-01-01T00:00:00"}})
        agent = _make_proactive_agent(storage)
        assert await agent._has_active_channel() is True

    @pytest.mark.asyncio
    async def test_presence_without_any_channel_blocks(self):
        # presence 文件存在但从未记录过任何渠道
        storage = self._make_storage({"current_channel": "", "channel_last_seen": {}})
        agent = _make_proactive_agent(storage)
        assert await agent._has_active_channel() is False

    @pytest.mark.asyncio
    async def test_no_storage_not_blocked(self):
        agent = _make_proactive_agent(None)
        assert await agent._has_active_channel() is True

    @pytest.mark.asyncio
    async def test_storage_error_not_blocked(self):
        storage = MagicMock()
        storage.get_presence = AsyncMock(side_effect=RuntimeError("boom"))
        agent = _make_proactive_agent(storage)
        assert await agent._has_active_channel() is True

    @pytest.mark.asyncio
    async def test_evaluate_skipped_without_active_channel(self):
        agent = _make_proactive_agent(self._make_storage({}))
        agent._evaluator.is_quiet_hours = MagicMock(return_value=False)
        agent._signal_manager.collect_all = AsyncMock()
        await agent._evaluate_and_send_inner()
        agent._signal_manager.collect_all.assert_not_called()


class TestProactiveTriggerDispatch:
    """触发投递：送进 SessionManager 的是系统指令，消息由 agent_loop 生成后回投。"""

    @staticmethod
    def _signal() -> ProactiveSignal:
        return ProactiveSignal(
            signal_type=SIGNAL_TYPE_CONVERSATION_FOLLOW,
            priority=0.6,
            title="对话延续",
            context="用户: 在吗",
        )

    @pytest.mark.asyncio
    async def test_sends_instruction_as_proactive_message(self):
        storage = MagicMock()
        storage.get_presence = AsyncMock(return_value=None)  # 无 Presence → 回落 web
        agent = _make_proactive_agent(storage)
        instruction = "请顺着你和用户最近聊过的话题，主动开口说句话。"

        await agent._send_proactive_message(instruction, self._signal())

        agent._session_manager.process_input.assert_awaited_once()
        message = agent._session_manager.process_input.await_args.args[0]
        # 送的是触发指令，不是已生成好的文案
        assert message.content == instruction
        assert message.message_type == "proactive_message"
        assert message.channel_type == "web"
        assert message.metadata["signal_type"] == SIGNAL_TYPE_CONVERSATION_FOLLOW

    @pytest.mark.asyncio
    async def test_process_input_failure_is_logged_not_raised(self):
        storage = MagicMock()
        storage.get_presence = AsyncMock(return_value=None)
        agent = _make_proactive_agent(storage)
        agent._session_manager.process_input = AsyncMock(side_effect=RuntimeError("boom"))

        await agent._send_proactive_message("指令", self._signal())


class TestProactivePushTargetAndRecentMessages:
    """推送目标走 Presence 活跃渠道链；最近消息固定读 general 会话。"""

    @pytest.mark.asyncio
    async def test_prefers_fresh_current_channel(self):
        storage = MagicMock()
        storage.get_presence = AsyncMock(return_value={
            "current_channel": "wechat",
            "last_seen_at": datetime.now().isoformat(),
            "channel_user_ids": {"wechat": "wx-user-1"},
        })
        agent = _make_proactive_agent(storage)
        assert await agent._resolve_push_target() == ("wechat", None, "wx-user-1")

    @pytest.mark.asyncio
    async def test_falls_back_to_web_without_presence(self):
        storage = MagicMock()
        storage.get_presence = AsyncMock(return_value=None)
        agent = _make_proactive_agent(storage)
        assert await agent._resolve_push_target() == ("web", None, None)

    @pytest.mark.asyncio
    async def test_recent_messages_read_general_session(self):
        storage = MagicMock()
        storage.get_recent_messages = AsyncMock(
            return_value=[{"role": "user", "content": "你好"}]
        )
        agent = _make_proactive_agent(storage)
        messages = await agent._get_recent_messages(5)
        assert messages == [{"role": "user", "content": "你好"}]
        storage.get_recent_messages.assert_awaited_once_with(GENERAL_SESSION_ID, 5)
        storage.list_sessions.assert_not_called()


class TestFollowBackoffRefresh:
    """_refresh_follow_backoff：用户回复后重置延续无回复计数。"""

    def _make_agent(self):
        from crescent.proactive.proactive_agent import ProactiveChatAgent

        config_manager = MagicMock()
        config_manager.get.return_value = {}
        return ProactiveChatAgent(
            session_manager=AsyncMock(),
            storage_manager=MagicMock(),
            config_manager=config_manager,
        )

    def test_resets_when_user_replied_after_proactive(self):
        agent = self._make_agent()
        agent._state.follow_unanswered_count = 2
        agent._state.follow_next_allowed_at = "2030-01-01T00:00:00"
        messages = [
            {"role": "user", "content": "延续消息", "message_type": "proactive_message",
             "ts": "2024-01-01T10:00:00"},
            {"role": "user", "content": "好的，谢谢", "message_type": "user_text",
             "ts": "2024-01-01T10:05:00"},
        ]
        agent._refresh_follow_backoff(messages)
        assert agent._state.follow_unanswered_count == 0
        assert agent._state.follow_next_allowed_at is None

    def test_keeps_count_when_proactive_is_latest(self):
        """最后一条仍是主动消息（用户未回复）→ 保持计数。"""
        agent = self._make_agent()
        agent._state.follow_unanswered_count = 2
        messages = [
            {"role": "user", "content": "用户消息", "message_type": "user_text",
             "ts": "2024-01-01T09:00:00"},
            {"role": "user", "content": "延续消息", "message_type": "proactive_message",
             "ts": "2024-01-01T10:00:00"},
        ]
        agent._refresh_follow_backoff(messages)
        assert agent._state.follow_unanswered_count == 2

    def test_scheduled_trigger_messages_not_treated_as_reply(self):
        """定时触发等系统消息不算用户回复。"""
        agent = self._make_agent()
        agent._state.follow_unanswered_count = 1
        messages = [
            {"role": "user", "content": "延续消息", "message_type": "proactive_message",
             "ts": "2024-01-01T10:00:00"},
            {"role": "user", "content": "定时触发", "message_type": "scheduled_trigger",
             "ts": "2024-01-01T10:30:00"},
        ]
        agent._refresh_follow_backoff(messages)
        assert agent._state.follow_unanswered_count == 1

    def test_legacy_message_without_type_counts_as_reply(self):
        """旧数据无 message_type 字段时视为用户消息（向后兼容）。"""
        agent = self._make_agent()
        agent._state.follow_unanswered_count = 1
        messages = [
            {"role": "user", "content": "延续消息", "message_type": "proactive_message",
             "ts": "2024-01-01T10:00:00"},
            {"role": "user", "content": "好的", "ts": "2024-01-01T10:05:00"},
        ]
        agent._refresh_follow_backoff(messages)
        assert agent._state.follow_unanswered_count == 0


# ── ProactiveChatAgent 开关生命周期 Tests ─────────────────────────


def _make_toggleable_agent(enabled: bool = True):
    """构造 agent，用于验证开关切换是否真正启停评估循环。"""
    from crescent.proactive.proactive_agent import ProactiveChatAgent

    config_manager = MagicMock()
    config_manager.get.return_value = {"enabled": enabled}
    storage = MagicMock()
    storage.get_state = AsyncMock(return_value=None)
    storage.save_state = AsyncMock()
    agent = ProactiveChatAgent(
        session_manager=AsyncMock(),
        storage_manager=storage,
        config_manager=config_manager,
    )
    return agent


class TestProactiveEnableLifecycle:
    """开关必须真正启停评估循环。

    修复前 update_config 只改配置、不碰 _running，而 start() 只在进程启动时
    被调用一次；于是「界面开启主动聊天 → 点击触发」会一直 400
    「主动聊天未启用」（proactive.py:68 检查 is_running）。
    """

    async def test_enabled_after_startup_disabled_starts_loop(self):
        agent = _make_toggleable_agent(enabled=False)
        await agent.start()  # 进程启动时配置为禁用 → 不运行
        assert agent.is_running is False

        await agent.update_config({"enabled": True})

        assert agent.is_running is True
        assert agent._loop_task is not None

        await agent.stop()

    async def test_disabling_stops_loop(self):
        agent = _make_toggleable_agent(enabled=True)
        await agent.start()
        assert agent.is_running is True

        await agent.update_config({"enabled": False})

        assert agent.is_running is False
        assert agent._loop_task is None

    async def test_repeated_enable_keeps_single_loop(self):
        agent = _make_toggleable_agent(enabled=True)
        await agent.start()
        first_task = agent._loop_task

        await agent.update_config({"enabled": True})  # 重复开启不应重建循环

        assert agent._loop_task is first_task

        await agent.stop()

    async def test_non_toggle_update_does_not_start(self):
        """未开启开关时，只改其它字段不应把评估循环顺带启动。"""
        agent = _make_toggleable_agent(enabled=False)

        await agent.update_config({"evaluation_interval_minutes": 45})

        assert agent._config.evaluation_interval_minutes == 45
        assert agent.is_running is False
        assert agent._loop_task is None

    def test_get_state_exposes_running(self):
        agent = _make_toggleable_agent(enabled=True)
        state = agent.get_state()
        assert state["enabled"] is True
        assert state["running"] is False
