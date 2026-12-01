"""PushTargetResolver — 通用推送目标解析器。

纯函数，数据驱动：根据用户 Presence 决定一条主动/定时消息应当投递到哪个渠道。

设计原则（详见对话架构决策）：
  - 插件可插拔，核心层不认识任何具体渠道名，也不对渠道做 if/else 特判。
  - 本模块只消费 Presence 数据（current_channel / last_seen_at /
    current_account_id / preferred_channel / channel_last_seen / channel_user_ids），
    返回 (channel, account_id, platform_sender_id)，由调用方交给对应插件的通用 send_message。

优先级：
  0. force_configured 且显式指定目标 → 直推指定渠道（不受活跃状态覆盖）
  1. 用户当前活跃渠道且足够新鲜 → 投递该渠道（带回 account_id）
  2. 调用方显式指定的目标渠道（如定时任务 target_channel）
  3. 用户偏好渠道（presence['preferred_channel']）
  4. 用户最近活跃过的任意渠道
  5. 都没有 → (None, None, None)，交由调用方兜底（例如回落 web / WebSocket）

该 "新鲜度窗口" 由 PRESENCE_WINDOW_MINUTES 控制：超过该时长未活跃，
视为用户已离开该端，不再作为首选。
"""

from __future__ import annotations

from datetime import datetime

# 超过该分钟数未活跃，视为用户已离开该端
PRESENCE_WINDOW_MINUTES: int = 10

# P1-6: 分支 4（最近活跃渠道）的时效窗口：超过该秒数未活跃的渠道视为无效候选，避免盲投旧渠道
CHANNEL_LAST_SEEN_WINDOW_SECONDS: int = 24 * 3600


def resolve_push_target(
    presence: dict | None,
    configured_target: str | None = None,
    now: datetime | None = None,
    presence_window_minutes: int = PRESENCE_WINDOW_MINUTES,
    force_configured: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """解析推送目标渠道、账号与平台发送者 ID。

    Args:
        presence: 用户 Presence 字典（来自 StorageManager.get_presence），可为 None。
        configured_target: 调用方显式指定的目标渠道（如定时任务的 target_channel）。
        now: 当前时间（测试可注入，默认 datetime.now()）。
        presence_window_minutes: 活跃度新鲜窗口（分钟）。
        force_configured: 为 True 且 configured_target 非空时，直接返回指定渠道
            （跳过活跃渠道优先），用于定时任务“指定渠道直推”语义。

    Returns:
        (channel, account_id, platform_sender_id) 元组；
        channel 为 None 时表示无任何可用信息。
        platform_sender_id 来自 presence["channel_user_ids"][channel]，
        供渠道插件回复时定位平台侧用户（单人助手统一 user_id 后必须）。
    """
    now = now or datetime.now()

    def _sender(channel: str | None) -> str | None:
        """从 presence 的 channel_user_ids 中取目标渠道的平台发送者 ID。"""
        if not presence or not channel:
            return None
        return (presence.get("channel_user_ids") or {}).get(channel)

    # 0. 指定渠道直推：不受当前活跃状态覆盖
    if force_configured and configured_target:
        return configured_target, None, _sender(configured_target)

    # 1. 当前活跃渠道且新鲜 → 首选
    if presence:
        cur = presence.get("current_channel")
        last = presence.get("last_seen_at")
        if cur and last:
            try:
                last_dt = datetime.fromisoformat(last)
                fresh = (now - last_dt).total_seconds() <= presence_window_minutes * 60
            except (ValueError, TypeError):
                fresh = False
            if fresh:
                return cur, presence.get("current_account_id"), _sender(cur)

    # 2. 显式指定目标
    if configured_target:
        return configured_target, None, _sender(configured_target)

    # 3. 偏好渠道
    if presence and presence.get("preferred_channel"):
        return presence["preferred_channel"], None, _sender(presence["preferred_channel"])

    # 4. 最近活跃过的任意渠道（P1-6: 加时效校验，超过 24h 未活跃视为无效候选）
    if presence:
        channel_last_seen = presence.get("channel_last_seen") or {}
        candidates: dict = {}
        for ch, ts in channel_last_seen.items():
            try:
                last_dt = datetime.fromisoformat(ts)
                if (now - last_dt).total_seconds() <= CHANNEL_LAST_SEEN_WINDOW_SECONDS:
                    candidates[ch] = ts
            except (ValueError, TypeError):
                continue
        if candidates:
            best = max(candidates.items(), key=lambda kv: kv[1])[0]
            return best, None, _sender(best)

    # 5. 无可用信息
    return None, None, None
