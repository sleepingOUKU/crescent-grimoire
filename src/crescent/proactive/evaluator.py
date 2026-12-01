"""Proactive evaluator — 评估决策与频率控制。

负责从信号到决策的转换：
  1. 频率控制检查（免打扰时段、最小间隔、延续每日上限）
  2. 信号排序与选择
"""

from __future__ import annotations

import logging
from datetime import datetime

from crescent.proactive.models import (
    ProactiveConfig,
    ProactiveSignal,
    ProactiveState,
)

logger = logging.getLogger(__name__)

# 同类信号冷却时间（分钟）
_SAME_TYPE_COOLDOWN_MINUTES = 120


class ProactiveEvaluator:
    """评估决策器。

    职责:
        1. 频率控制 — 免打扰时段、最小间隔、延续每日上限、同类冷却
        2. 信号排序 — 按 priority 降序取 top-1
    """

    def __init__(self, config: ProactiveConfig) -> None:
        self._config = config

    def evaluate(
        self,
        signals: list[ProactiveSignal],
        state: ProactiveState,
    ) -> ProactiveSignal | None:
        """评估信号列表，返回最佳信号或 None。

        Args:
            signals: 采集到的所有信号
            state:   当前运行时状态

        Returns:
            最佳信号（priority 最高者），或 None 表示本轮不触发。
        """
        if not signals:
            return None

        # ── 1. 频率控制预检 ──
        if not self._check_frequency_control(state):
            return None

        # ── 2. 过滤同类冷却中的信号 ──
        filtered = self._filter_cooldown(signals, state)
        if not filtered:
            logger.debug("Evaluator: 所有信号处于冷却中，跳过")
            return None

        # ── 3. 按 priority 降序排序，取 top-1 ──
        filtered.sort(key=lambda s: s.priority, reverse=True)
        best = filtered[0]

        logger.info("Evaluator: 选中信号 [%s] priority=%.2f", best.title, best.priority)
        return best

    def is_quiet_hours(self, now: datetime | None = None) -> bool:
        """检查当前是否在免打扰时段。"""
        if now is None:
            now = datetime.now()

        try:
            start_h, start_m = map(int, self._config.quiet_hours_start.split(":"))
            end_h, end_m = map(int, self._config.quiet_hours_end.split(":"))
        except (ValueError, AttributeError):
            return False

        current_minutes = now.hour * 60 + now.minute
        start_minutes = start_h * 60 + start_m
        end_minutes = end_h * 60 + end_m

        if start_minutes <= end_minutes:
            # 同日区间，如 08:00-23:00
            return start_minutes <= current_minutes < end_minutes
        else:
            # 跨日区间，如 23:00-08:00
            return current_minutes >= start_minutes or current_minutes < end_minutes

    def _check_frequency_control(self, state: ProactiveState) -> bool:
        """综合频率控制检查。返回 True 表示允许发送。"""
        now = datetime.now()

        # 1. 免打扰时段
        if self.is_quiet_hours(now):
            logger.debug("Evaluator: 免打扰时段，跳过")
            return False

        # 2. 每日重置
        state.reset_daily_if_needed()

        # 3. 每日上限（仅统计会话延续；日程提醒不受每日上限限制）
        if state.today_follow_count >= self._config.max_daily_messages:
            logger.debug(
                "Evaluator: 会话延续已达每日上限 %d，跳过",
                self._config.max_daily_messages,
            )
            return False

        # 4. 最小间隔
        if state.last_proactive_at:
            try:
                last_dt = datetime.fromisoformat(state.last_proactive_at)
                elapsed_minutes = (now - last_dt).total_seconds() / 60
                if elapsed_minutes < self._config.min_interval_minutes:
                    logger.debug(
                        "Evaluator: 距上次主动消息仅 %.1f 分钟 < %d 分钟，跳过",
                        elapsed_minutes,
                        self._config.min_interval_minutes,
                    )
                    return False
            except (ValueError, TypeError):
                pass

        return True

    def _filter_cooldown(
        self,
        signals: list[ProactiveSignal],
        state: ProactiveState,
    ) -> list[ProactiveSignal]:
        """过滤掉处于同类冷却期的信号。"""
        if not state.last_signal_type or not state.last_signal_at:
            return signals

        try:
            last_dt = datetime.fromisoformat(state.last_signal_at)
            elapsed_minutes = (datetime.now() - last_dt).total_seconds() / 60
        except (ValueError, TypeError):
            return signals

        if elapsed_minutes >= _SAME_TYPE_COOLDOWN_MINUTES:
            return signals  # 冷却期已过

        # 过滤掉与上次相同类型的信号
        return [s for s in signals if s.signal_type != state.last_signal_type]
