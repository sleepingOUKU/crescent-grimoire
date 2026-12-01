"""PresenceMixin — 用户 Presence 更新（内存缓存 + 落盘策略）。"""

from __future__ import annotations

import logging
from datetime import datetime

from crescent.models.message import ChannelMessage

logger = logging.getLogger(__name__)


class PresenceMixin:
    """用户当前活跃渠道 / 账号 / 各渠道最近活跃时间维护。"""

    async def _update_presence(self, message: ChannelMessage) -> None:
        """更新用户 Presence（当前活跃渠道/账号/各渠道最近活跃时间）。

        通用实现：仅依赖 message.channel_type 与 message.metadata.get("account_id")，
        不按具体渠道名做特判。account_id 由对应渠道插件在规范化消息时
        自行写入 metadata（如微信写入 self._account_id）。

        同时记录各渠道的平台发送者 ID（metadata["platform_sender_id"]）到
        presence["channel_user_ids"]，供主动推送时解析回复目标。

        同时维护 presence["preferred_channel"]（P1-5）：当用户连续 5 次从同一渠道
        发消息时写入，供 push_resolver 分支 3 作为推送偏好；用户换常用渠道后推送自动跟随。

        优化：使用内存缓存减少磁盘写入频率，仅在以下情况落盘：
          - current_channel 发生变化（渠道切换）
          - current_account_id 发生变化（账号切换）
          - channel_user_ids 发生变化
          - preferred_channel 发生变化
          - 距上次落盘超过 60 秒（定期刷新 last_seen_at / channel_last_seen）
        """
        now = message.timestamp
        account_id = (message.metadata or {}).get("account_id")
        platform_sender_id = (message.metadata or {}).get("platform_sender_id")
        user_id = message.user_id

        # 从内存缓存读取（避免每次磁盘 read）
        cached = self._presence_cache.get(user_id)
        if cached is None:
            cached = await self._storage.get_presence(user_id) or {}
            self._presence_cache[user_id] = cached

        channel_last_seen = dict(cached.get("channel_last_seen", {}))
        channel_last_seen[message.channel_type] = now

        # 记录各渠道的平台发送者 ID（供推送回复路由）
        channel_user_ids = dict(cached.get("channel_user_ids", {}))
        sender_changed = False
        if platform_sender_id:
            sender_changed = channel_user_ids.get(message.channel_type) != platform_sender_id
            channel_user_ids[message.channel_type] = platform_sender_id

        new_channel = message.channel_type
        old_channel = cached.get("current_channel")
        new_account_id = account_id or cached.get("current_account_id")
        old_account_id = cached.get("current_account_id")

        # 更新内存缓存
        cached.update(
            {
                "current_channel": new_channel,
                "last_seen_at": now,
                "channel_last_seen": channel_last_seen,
                "channel_user_ids": channel_user_ids,
            }
        )
        if account_id:
            cached["current_account_id"] = account_id

        # 判断是否需要落盘：渠道切换 / 账号切换 / 发送者ID变化 / 超过 60 秒未落盘
        channel_changed = new_channel != old_channel
        account_changed = new_account_id != old_account_id
        last_write = cached.get("_last_write_at")
        stale = True
        if last_write:
            # message.timestamp 是 ISO 字符串，需解析后再比较（修复 str - datetime TypeError）
            try:
                elapsed = (
                    datetime.fromisoformat(now) - datetime.fromisoformat(last_write)
                ).total_seconds()
                stale = elapsed > 60
            except (ValueError, TypeError):
                pass

        # P1-5: 连续 5 次从同一渠道发消息 → 维护 preferred_channel（推送偏好自动跟随）
        streak = int(cached.get("_channel_streak", 0))
        if old_channel and new_channel == old_channel:
            streak += 1
        else:
            streak = 1
        cached["_channel_streak"] = streak
        preferred_changed = streak >= 5 and cached.get("preferred_channel") != new_channel
        if preferred_changed:
            cached["preferred_channel"] = new_channel

        if channel_changed or account_changed or sender_changed or preferred_changed or stale:
            updates: dict = {
                "current_channel": new_channel,
                "last_seen_at": now,
                "channel_last_seen": channel_last_seen,
                "channel_user_ids": channel_user_ids,
            }
            if preferred_changed:
                updates["preferred_channel"] = new_channel
            if account_id:
                updates["current_account_id"] = account_id
            elif old_account_id and old_channel == new_channel:
                updates["current_account_id"] = old_account_id
            await self._storage.update_presence(user_id, updates)
            cached["_last_write_at"] = now
