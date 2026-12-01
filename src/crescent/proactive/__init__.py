"""Proactive chat module — AI 主动聊天功能。

支持周期性自主评估 + 事件驱动两种触发模式，
覆盖日程提醒、对话延续两大场景。
"""

from crescent.proactive.evaluator import ProactiveEvaluator
from crescent.proactive.generator import ProactiveGenerator
from crescent.proactive.models import (
    ProactiveConfig,
    ProactiveSignal,
    ProactiveState,
    SignalContext,
)
from crescent.proactive.proactive_agent import ProactiveChatAgent
from crescent.proactive.signal_provider import (
    BaseSignalProvider,
    ConversationFollowProvider,
    ScheduleSignalProvider,
    SignalProviderManager,
)

__all__ = [
    "ProactiveConfig",
    "ProactiveSignal",
    "ProactiveState",
    "SignalContext",
    "BaseSignalProvider",
    "ScheduleSignalProvider",
    "ConversationFollowProvider",
    "SignalProviderManager",
    "ProactiveEvaluator",
    "ProactiveGenerator",
    "ProactiveChatAgent",
]
