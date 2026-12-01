"""Proactive chat data models — 主动聊天数据模型。

定义主动聊天的核心数据结构：
  - ProactiveSignal: 采集到的主动信号
  - ProactiveConfig: 主动聊天配置
  - ProactiveState: 运行时状态（可持久化）
  - SignalContext: 信号采集上下文（传递给 Provider 的依赖注入）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from crescent.models.constants import OWNER_USER_ID

# ── 信号类型常量 ──────────────────────────────────────────────────

SIGNAL_TYPE_SCHEDULE_REMINDER = "schedule_reminder"
SIGNAL_TYPE_CONVERSATION_FOLLOW = "conversation_follow"

ALL_SIGNAL_TYPES = (
    SIGNAL_TYPE_SCHEDULE_REMINDER,
    SIGNAL_TYPE_CONVERSATION_FOLLOW,
)

# 会话延续：连续无回复达到该次数后停止延续（直到用户回复重置）
FOLLOW_MAX_UNANSWERED = 3


@dataclass
class ProactiveSignal:
    """采集到的主动信号。

    属性:
        signal_type: 信号类型（schedule_reminder / conversation_follow）
        priority:    信号强度 0.0-1.0（越高越值得触发）
        title:       信号标题（如"早安问候"）
        context:     信号上下文（供 LLM 生成消息用的素材文本）
        metadata:    扩展数据（如关联的 schedule_id、话题关键词等）
    """

    signal_type: str
    priority: float
    title: str
    context: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # 限制 priority 范围
        self.priority = max(0.0, min(1.0, self.priority))


@dataclass
class ProactiveConfig:
    """主动聊天配置。

    从 global_config.json 的 proactive 段加载。

    属性:
        enabled:                      是否启用主动聊天
        evaluation_interval_minutes:  评估周期（分钟）
        min_interval_minutes:         两次主动消息最小间隔（分钟）；
                                      同时是延续消息无回复指数后退的基准间隔
        quiet_hours_start:            免打扰开始时间（HH:MM 格式）
        quiet_hours_end:              免打扰结束时间（HH:MM 格式）
        max_daily_messages:           每日最大「会话延续」消息数（日程提醒不受限）
        enabled_scenes:               启用的场景列表
    """

    enabled: bool = True
    evaluation_interval_minutes: int = 30
    min_interval_minutes: int = 60
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "08:00"
    max_daily_messages: int = 8
    enabled_scenes: list[str] = field(
        default_factory=lambda: [
            SIGNAL_TYPE_SCHEDULE_REMINDER,
            SIGNAL_TYPE_CONVERSATION_FOLLOW,
        ]
    )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProactiveConfig:
        """从配置字典构造，忽略未知字段。"""
        known_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {}
        for key, value in data.items():
            if key in known_fields:
                filtered[key] = value
        return cls(**filtered)

    def is_scene_enabled(self, signal_type: str) -> bool:
        """检查指定场景是否启用。"""
        return signal_type in self.enabled_scenes


@dataclass
class ProactiveState:
    """主动聊天运行时状态（可持久化到存储）。

    属性:
        last_proactive_at:       上次主动联系时间（ISO 8601）
        today_message_count:     今日已发送消息总数（统计用）
        today_follow_count:      今日已发送「会话延续」消息数（每日上限只计此值）
        today_date:              当前日期（YYYY-MM-DD，用于日重置）
        last_signal_type:        上次触发的信号类型（用于同类冷却）
        last_signal_at:          上次触发信号的时间（用于同类冷却）
        follow_unanswered_count: 连续未获用户回复的延续消息数（用户回复后重置）
        follow_next_allowed_at:  下次允许发送延续消息的时间（指数后退，ISO 8601）
    """

    last_proactive_at: str | None = None
    today_message_count: int = 0
    today_follow_count: int = 0
    today_date: str = ""
    last_signal_type: str = ""
    last_signal_at: str | None = None
    follow_unanswered_count: int = 0
    follow_next_allowed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """序列化为字典（用于持久化）。"""
        return {
            "last_proactive_at": self.last_proactive_at,
            "today_message_count": self.today_message_count,
            "today_follow_count": self.today_follow_count,
            "today_date": self.today_date,
            "last_signal_type": self.last_signal_type,
            "last_signal_at": self.last_signal_at,
            "follow_unanswered_count": self.follow_unanswered_count,
            "follow_next_allowed_at": self.follow_next_allowed_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProactiveState:
        """从字典反序列化。"""
        return cls(
            last_proactive_at=data.get("last_proactive_at"),
            today_message_count=data.get("today_message_count", 0),
            today_follow_count=data.get("today_follow_count", 0),
            today_date=data.get("today_date", ""),
            last_signal_type=data.get("last_signal_type", ""),
            last_signal_at=data.get("last_signal_at"),
            follow_unanswered_count=data.get("follow_unanswered_count", 0),
            follow_next_allowed_at=data.get("follow_next_allowed_at"),
        )

    def reset_daily_if_needed(self) -> None:
        """如果日期已变更，重置每日计数。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if self.today_date != today:
            self.today_date = today
            self.today_message_count = 0
            self.today_follow_count = 0

    def record_message(self, signal_type: str) -> None:
        """记录一次主动消息发送。"""
        now = datetime.now()
        self.last_proactive_at = now.isoformat()
        self.today_message_count += 1
        if signal_type == SIGNAL_TYPE_CONVERSATION_FOLLOW:
            # 每日上限只限制会话延续，日程提醒不计数
            self.today_follow_count += 1
        self.last_signal_type = signal_type
        self.last_signal_at = now.isoformat()

    def record_follow_sent(self, base_interval_minutes: int) -> None:
        """记录一条延续消息已发出：累计无回复次数，并按指数后退设置下次允许时间。

        后退间隔 = base_interval_minutes × 2^(已无回复次数-1)；
        连续 FOLLOW_MAX_UNANSWERED 次无回复后由 follow_blocked() 拦截，
        直到用户回复（reset_follow_backoff）。
        """
        self.follow_unanswered_count += 1
        delay_minutes = base_interval_minutes * (2 ** (self.follow_unanswered_count - 1))
        self.follow_next_allowed_at = (
            datetime.now() + timedelta(minutes=delay_minutes)
        ).isoformat()

    def follow_blocked(self, now: datetime | None = None) -> bool:
        """会话延续是否被后退机制拦截。

        拦截条件：连续无回复次数已达上限（停止延续），或未到下次允许时间（后退等待）。
        """
        if now is None:
            now = datetime.now()
        if self.follow_unanswered_count >= FOLLOW_MAX_UNANSWERED:
            return True
        if self.follow_next_allowed_at:
            try:
                return now < datetime.fromisoformat(self.follow_next_allowed_at)
            except (ValueError, TypeError):
                return False
        return False

    def reset_follow_backoff(self) -> None:
        """用户已回复：重置延续后退状态，恢复正常的延续节奏。"""
        self.follow_unanswered_count = 0
        self.follow_next_allowed_at = None


@dataclass
class SignalContext:
    """信号采集上下文（传递给 Provider 的依赖注入容器）。

    包含 Provider 可能需要的各种外部依赖，避免硬编码全局引用。
    """

    user_id: str = OWNER_USER_ID
    config: ProactiveConfig | None = None
    state: ProactiveState | None = None
    storage_manager: Any | None = None
    config_manager: Any | None = None
    scheduler_agent: Any | None = None
    memory_store: Any | None = None
    recent_messages: list[dict[str, Any]] = field(default_factory=list)
