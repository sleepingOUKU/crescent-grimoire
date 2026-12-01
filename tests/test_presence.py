"""Presence 存储与通用推送目标解析测试。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from crescent.routing.push_resolver import (
    PRESENCE_WINDOW_MINUTES,
    resolve_push_target,
)
from crescent.storage.in_memory_stores import InMemoryAppendStore, InMemoryStateStore
from crescent.storage.storage_manager import StorageManager


@pytest.fixture
def storage() -> StorageManager:
    """用内存存储构造真实 StorageManager，隔离且快速。"""
    return StorageManager(InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://test")


# ── StorageManager.Presence 读写 ────────────────────────────


class TestPresenceStore:
    async def test_get_missing_returns_none(self, storage: StorageManager) -> None:
        assert await storage.get_presence("u1") is None

    async def test_update_creates_and_reads(self, storage: StorageManager) -> None:
        await storage.update_presence("u1", {"current_channel": "web", "last_seen_at": "t1"})
        p = await storage.get_presence("u1")
        assert p["current_channel"] == "web"
        assert p["last_seen_at"] == "t1"

    async def test_update_merges(self, storage: StorageManager) -> None:
        await storage.update_presence("u1", {"current_channel": "web", "last_seen_at": "t1"})
        await storage.update_presence("u1", {"preferred_channel": "wechat"})
        p = await storage.get_presence("u1")
        assert p["current_channel"] == "web"          # 旧字段保留
        assert p["preferred_channel"] == "wechat"     # 新字段合并

    async def test_presence_path_isolation(self, storage: StorageManager) -> None:
        await storage.update_presence("u1", {"current_channel": "web"})
        await storage.update_presence("u2", {"current_channel": "qq"})
        assert (await storage.get_presence("u1"))["current_channel"] == "web"
        assert (await storage.get_presence("u2"))["current_channel"] == "qq"


# ── resolve_push_target（纯函数，数据驱动） ─────────────────────


class TestResolvePushTarget:
    def _now(self) -> datetime:
        return datetime(2026, 7, 15, 12, 0, 0)

    def test_fresh_current_channel_wins_with_account(self) -> None:
        now = self._now()
        presence = {
            "current_channel": "wechat",
            "last_seen_at": now.isoformat(),
            "current_account_id": "acc-2",
        }
        assert resolve_push_target(presence, now=now) == ("wechat", "acc-2", None)

    def test_stale_current_channel_falls_to_preferred(self) -> None:
        now = self._now()
        stale = (now - timedelta(minutes=30)).isoformat()
        presence = {
            "current_channel": "wechat",
            "last_seen_at": stale,
            "preferred_channel": "qq",
        }
        # 超过新鲜窗口 → 回落到偏好渠道
        assert resolve_push_target(presence, now=now) == ("qq", None, None)

    def test_stale_without_preferred_falls_to_most_recent(self) -> None:
        now = self._now()
        stale = (now - timedelta(minutes=99)).isoformat()
        presence = {
            "current_channel": "wechat",
            "last_seen_at": stale,
            "channel_last_seen": {
                "web": (now - timedelta(minutes=5)).isoformat(),
                "qq": (now - timedelta(minutes=60)).isoformat(),
            },
        }
        # 最近活跃的是 web
        assert resolve_push_target(presence, now=now) == ("web", None, None)

    def test_fresh_current_beats_configured(self) -> None:
        now = self._now()
        presence = {
            "current_channel": "wechat",
            "last_seen_at": now.isoformat(),
            "current_account_id": "acc-9",
        }
        # 即便显式指定 qq，新鲜活跃端仍优先
        assert resolve_push_target(presence, configured_target="qq", now=now) == ("wechat", "acc-9", None)

    def test_no_presence_uses_configured(self) -> None:
        assert resolve_push_target(None, configured_target="web") == ("web", None, None)

    def test_force_configured_bypasses_fresh_presence(self) -> None:
        """force_configured：指定渠道直推，不被新鲜活跃端覆盖，仍带回平台发送者 ID。"""
        now = self._now()
        presence = {
            "current_channel": "wechat",
            "last_seen_at": now.isoformat(),
            "current_account_id": "acc-9",
            "channel_user_ids": {"qq": "qq_sender_1"},
        }
        assert resolve_push_target(
            presence, configured_target="qq", now=now, force_configured=True
        ) == ("qq", None, "qq_sender_1")

    def test_force_configured_without_target_falls_through(self) -> None:
        """force_configured 但无指定渠道 → 仍走活跃解析链。"""
        now = self._now()
        presence = {
            "current_channel": "wechat",
            "last_seen_at": now.isoformat(),
        }
        assert resolve_push_target(presence, now=now, force_configured=True) == ("wechat", None, None)

    def test_nothing_returns_none(self) -> None:
        assert resolve_push_target(None) == (None, None, None)
        assert resolve_push_target({}) == (None, None, None)

    def test_window_boundary(self) -> None:
        now = self._now()
        # 恰好在窗口边界（等于窗口时长）→ 仍视为新鲜
        at_edge = (now - timedelta(minutes=PRESENCE_WINDOW_MINUTES)).isoformat()
        presence = {"current_channel": "wechat", "last_seen_at": at_edge}
        assert resolve_push_target(presence, now=now) == ("wechat", None, None)
        # 超过 1 秒 → 陈旧
        beyond = (now - timedelta(minutes=PRESENCE_WINDOW_MINUTES, seconds=1)).isoformat()
        presence["last_seen_at"] = beyond
        assert resolve_push_target(presence, now=now) == (None, None, None)

    def test_bad_timestamp_treated_as_stale(self) -> None:
        now = self._now()
        presence = {"current_channel": "wechat", "last_seen_at": "not-a-date"}
        # 解析失败时视为不新鲜，回落
        assert resolve_push_target(presence, now=now) == (None, None, None)

    def test_platform_sender_id_resolved(self) -> None:
        """新鲜活跃渠道应带回 channel_user_ids 中的平台发送者 ID。"""
        now = self._now()
        presence = {
            "current_channel": "wechat",
            "last_seen_at": now.isoformat(),
            "current_account_id": "acc-1",
            "channel_user_ids": {"wechat": "wx-hash-123", "qq": "qq-openid-456"},
        }
        assert resolve_push_target(presence, now=now) == ("wechat", "acc-1", "wx-hash-123")
        # 显式指定 qq 时（不新鲜场景）也应带回 qq 的发送者 ID
        stale = (now - timedelta(minutes=30)).isoformat()
        presence["last_seen_at"] = stale
        assert resolve_push_target(presence, configured_target="qq", now=now) == (
            "qq", None, "qq-openid-456",
        )
