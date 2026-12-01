"""Signal providers — 主动聊天信号采集层。

2 种信号提供者：
  - ScheduleSignalProvider:     检查即将触发的定时任务
  - ConversationFollowProvider: 取最近 N 条对话作为续聊素材

SignalProviderManager 统一调度所有 Provider 采集信号。
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from crescent.proactive.models import (
    SIGNAL_TYPE_CONVERSATION_FOLLOW,
    SIGNAL_TYPE_SCHEDULE_REMINDER,
    ProactiveConfig,
    ProactiveSignal,
    SignalContext,
)

logger = logging.getLogger(__name__)


# ── 抽象基类 ──────────────────────────────────────────────────────


class BaseSignalProvider(ABC):
    """信号提供者抽象基类。"""

    signal_type: str = ""

    @abstractmethod
    async def collect(self, ctx: SignalContext) -> list[ProactiveSignal]:
        """采集信号，返回信号列表（可能为空）。"""

    def _is_enabled(self, ctx: SignalContext) -> bool:
        """检查此 Provider 的场景是否启用。"""
        config = ctx.config
        if config is None:
            return True
        return config.is_scene_enabled(self.signal_type)


# ── 日程/任务提醒信号 ────────────────────────────────────────────


class ScheduleSignalProvider(BaseSignalProvider):
    """检查即将触发的定时任务，提前提醒用户。"""

    signal_type = SIGNAL_TYPE_SCHEDULE_REMINDER

    # 提前提醒窗口（分钟）
    _REMINDER_WINDOW_MINUTES = 30

    async def collect(self, ctx: SignalContext) -> list[ProactiveSignal]:
        if not self._is_enabled(ctx):
            return []

        scheduler = ctx.scheduler_agent
        if scheduler is None:
            return []

        signals: list[ProactiveSignal] = []
        now = datetime.now()

        try:
            tasks = scheduler.list_tasks()
            for task in tasks:
                if not task.enabled or not task.next_run:
                    continue

                # 解析 next_run 时间
                try:
                    next_run = datetime.fromisoformat(task.next_run)
                    if next_run.tzinfo is not None:
                        next_run = next_run.astimezone().replace(tzinfo=None)
                except (ValueError, TypeError):
                    continue

                # 检查是否在提醒窗口内
                diff_minutes = (next_run - now).total_seconds() / 60
                if 0 < diff_minutes <= self._REMINDER_WINDOW_MINUTES:
                    signals.append(
                        ProactiveSignal(
                            signal_type=self.signal_type,
                            priority=0.85,  # 日程提醒优先级较高
                            title=f"日程提醒: {task.name}",
                            context=f"定时任务「{task.name}」将在 {int(diff_minutes)} 分钟后触发（{task.next_run}）。\n任务说明: {task.instruction}",  # noqa: E501
                            metadata={
                                "schedule_id": task.schedule_id,
                                "task_name": task.name,
                                "next_run": task.next_run,
                                "diff_minutes": diff_minutes,
                            },
                        )
                    )
        except Exception as e:
            logger.warning("ScheduleSignalProvider 采集失败: %s", e)

        return signals


class ConversationFollowProvider(BaseSignalProvider):
    """取最近的对话作为续聊素材，让 LLM 顺着聊下去。

    不匹配关键词、也不判断「话题是否完成」——只要最近有真实对话、
    且已静默够久（≥ ``min_interval_minutes``），就把素材交给 LLM 继续聊。
    """

    signal_type = SIGNAL_TYPE_CONVERSATION_FOLLOW

    # 续聊素材窗口（条，约 3 轮对话）；系统消息与任务占位不计入窗口
    _RECENT_WINDOW = 6
    # 素材中单条消息的截断长度
    _CONTENT_MAX_CHARS = 200

    async def collect(self, ctx: SignalContext) -> list[ProactiveSignal]:
        if not self._is_enabled(ctx):
            return []

        # 指数后退门控：上一条延续消息未获回复时按后退节奏等待；
        # 连续 3 次无回复后停止延续，直到用户回复（由 ProactiveAgent 检测并重置）
        state = ctx.state
        if state is not None and state.follow_blocked():
            return []

        # 素材：最近 N 条可用对话消息
        window = self._conversation_tail(ctx.recent_messages)
        if not window:
            return []

        # 静默门槛：刚聊完不接话，与「两次主动消息最小间隔」同一口径
        config = ctx.config or ProactiveConfig()
        if not self._quiet_enough(window, config.min_interval_minutes):
            return []

        transcript = "\n".join(line for line in (self._render(m) for m in window) if line)
        if not transcript:
            return []

        return [
            ProactiveSignal(
                signal_type=self.signal_type,
                priority=0.60,
                title="对话延续",
                context=(
                    f"用户最近的对话记录（{len(window)} 条）:\n{transcript}\n"
                    "已经有一段时间没说话了，可以顺着上面的对话自然地继续聊下去。"
                ),
                metadata={
                    "window_size": self._RECENT_WINDOW,
                    "message_count": len(window),
                    "last_ts": window[-1].get("ts", ""),
                    "transcript": transcript,
                },
            )
        ]

    @classmethod
    def _conversation_tail(cls, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """从消息尾部取最近 ``_RECENT_WINDOW`` 条可用对话消息。

        「可用」= 能渲染成素材行的消息（``_render`` 返回非 None）；
        系统触发消息、任务占位、空内容都不占窗口配额。
        """
        usable = [msg for msg in messages if cls._render(msg) is not None]
        return usable[-cls._RECENT_WINDOW :]

    @classmethod
    def _render(cls, msg: dict[str, Any]) -> str | None:
        """把一条落盘消息渲染成素材行；非对话内容返回 None。"""
        msg_type = msg.get("message_type")
        if msg_type == "scheduled_trigger":
            return None  # 定时触发的系统消息，不是对话内容
        if msg_type == "proactive_message":
            # 主动消息落盘时 role=user，但它其实是助手说的话
            # （口径同 ProactiveAgent._refresh_follow_backoff）
            return cls._line("助手", msg.get("content", ""))
        if msg.get("role") == "user":
            return cls._line("用户", msg.get("content", ""))
        if msg.get("role") == "assistant":
            if msg.get("type") == "task_submitted":
                return None  # 「任务已提交」占位，不是助手的真实回复
            if msg.get("type") == "task_result":
                content = msg.get("result") or msg.get("description", "")
            else:
                content = msg.get("content", "")
            return cls._line("助手", content)
        return None

    @classmethod
    def _line(cls, speaker: str, content: str) -> str | None:
        """拼一行素材；内容为空则返回 None。"""
        text = (content or "").strip().replace("\n", " ")[: cls._CONTENT_MAX_CHARS]
        if not text:
            return None
        return f"{speaker}: {text}"

    @staticmethod
    def _quiet_enough(window: list[dict[str, Any]], min_interval_minutes: int) -> bool:
        """最后一条消息距现在 ≥ min_interval_minutes 才算「静默够久」。

        时间戳缺失或无法解析时判为不够静默（放弃本轮，宁可少说也不插话）。
        """
        last_ts = ""
        for msg in reversed(window):
            last_ts = msg.get("ts") or ""
            if last_ts:
                break
        if not last_ts:
            return False

        try:
            last_dt = datetime.fromisoformat(last_ts)
            if last_dt.tzinfo is not None:
                last_dt = last_dt.astimezone().replace(tzinfo=None)
        except (ValueError, TypeError):
            return False

        elapsed_minutes = (datetime.now() - last_dt).total_seconds() / 60
        return elapsed_minutes >= min_interval_minutes


# ── Provider 管理器 ───────────────────────────────────────────────


class SignalProviderManager:
    """统一调度所有 Provider 采集信号。"""

    def __init__(self) -> None:
        self._providers: list[BaseSignalProvider] = [
            ScheduleSignalProvider(),
            ConversationFollowProvider(),
        ]

    async def collect_all(self, ctx: SignalContext) -> list[ProactiveSignal]:
        """从所有 Provider 采集信号，合并返回。"""
        all_signals: list[ProactiveSignal] = []
        for provider in self._providers:
            try:
                signals = await provider.collect(ctx)
                all_signals.extend(signals)
                if signals:
                    logger.debug(
                        "SignalProvider %s 采集到 %d 个信号", type(provider).__name__, len(signals)
                    )
            except Exception as e:
                logger.warning("SignalProvider %s 采集失败: %s", type(provider).__name__, e)
        return all_signals
