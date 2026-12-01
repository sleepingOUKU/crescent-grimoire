"""会话二分模型 + 入站 Presence 更新测试。

验证单人助手场景下的会话路由：
- Web / IM 渠道（is_general_assistant=true）入站且 session_id 留空时，
  统一解析到唯一的通用助手会话（跨端共享）。
- IM 渠道（is_general_assistant=false）入站时，解析到该渠道专属会话。
- 系统事件（定时/主动触发）归入通用助手会话，且不污染用户 Presence。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from crescent.models.constants import (
    CHANNEL_WORKSPACE_ID,
    GENERAL_WORKSPACE_ID,
    OWNER_USER_ID,
    SESSION_TYPE_CHANNEL,
    SESSION_TYPE_GENERAL,
)
from crescent.models.message import ChannelMessage
from crescent.routing.session_manager import SessionManager
from crescent.storage.in_memory_stores import InMemoryAppendStore, InMemoryStateStore
from crescent.storage.storage_manager import StorageManager


def _storage() -> StorageManager:
    return StorageManager(InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://t")


def _sm(storage: StorageManager) -> SessionManager:
    sm = SessionManager(
        intent_resolver=MagicMock(),
        task_queue=MagicMock(),
        task_registry=MagicMock(),
        storage_manager=storage,
        event_bus=MagicMock(),
    )
    sm._event_bus.publish = AsyncMock()
    # 系统事件走 TaskQueue.submit，需返回 dict
    sm._task_queue.submit = AsyncMock(return_value={"status": "queued"})
    return sm


def _msg(
    channel: str,
    user: str = OWNER_USER_ID,
    account_id=None,
    ts: str = "2026-07-15T12:00:00",
    is_general_assistant: bool | None = None,
    workspace_id: str | None = None,
) -> ChannelMessage:
    meta = {}
    if account_id is not None:
        meta["account_id"] = account_id
    if is_general_assistant is not None:
        meta["is_general_assistant"] = is_general_assistant
    ws = workspace_id or (
        GENERAL_WORKSPACE_ID
        if is_general_assistant is not False
        else CHANNEL_WORKSPACE_ID
    )
    return ChannelMessage(
        channel_type=channel, user_id=user, session_id="",
        content="hi", message_type="user_text", metadata=meta, timestamp=ts,
        workspace_id=ws,
    )


class TestSessionUnification:
    async def test_general_session_shared_across_channels(self) -> None:
        """Web 与通用助手 IM 渠道共享同一通用助手会话。"""
        storage = _storage()
        sm = _sm(storage)

        m_web = _msg("web", ts="2026-07-15T12:00:00")
        await sm._prepare_session(m_web)
        # 消息落盘已从 _prepare_session 移至意图解析后（状态查询不入历史，
        # 见多任务队列设计 §6.2），此处模拟完整流程中的落盘步骤
        await sm._save_message(m_web)
        sid_web = m_web.session_id

        m_wechat = _msg(
            "wechat", account_id="acc-1", is_general_assistant=True, ts="2026-07-15T12:05:00"
        )
        await sm._prepare_session(m_wechat)
        await sm._save_message(m_wechat)
        sid_wechat = m_wechat.session_id

        # 跨端复用同一通用助手会话
        assert sid_web == sid_wechat
        sess = await storage.get_session(sid_web)
        assert sess is not None
        assert sess["session_type"] == SESSION_TYPE_GENERAL
        assert sess["workspace_id"] == GENERAL_WORKSPACE_ID
        # 会话内两条消息均落盘
        msgs = await storage.get_recent_messages(sid_web, 10)
        assert len(msgs) == 2

    async def test_channel_session_isolated(self) -> None:
        """非通用助手 IM 渠道（is_general_assistant=false）使用渠道专属会话。"""
        storage = _storage()
        sm = _sm(storage)

        # 先建立通用助手会话
        m_web = _msg("web", ts="2026-07-15T12:00:00")
        await sm._prepare_session(m_web)
        sid_general = m_web.session_id

        # QQ 渠道配置为非通用助手 → 渠道专属会话
        m_qq = _msg("qq", is_general_assistant=False, ts="2026-07-15T12:05:00")
        await sm._prepare_session(m_qq)
        sid_qq = m_qq.session_id

        assert sid_qq != sid_general
        sess = await storage.get_session(sid_qq)
        assert sess["session_type"] == SESSION_TYPE_CHANNEL
        assert sess["channel_type"] == "qq"
        assert sess["workspace_id"] == CHANNEL_WORKSPACE_ID

        # 同渠道再次入站 → 复用同一渠道专属会话
        m_qq2 = _msg("qq", is_general_assistant=False, ts="2026-07-15T12:10:00")
        await sm._prepare_session(m_qq2)
        assert m_qq2.session_id == sid_qq

    async def test_general_session_unique(self) -> None:
        """通用助手会话全局唯一（多次解析不重复创建）。"""
        storage = _storage()
        sm = _sm(storage)

        sid1 = await sm._resolve_general_session()
        sid2 = await sm._resolve_general_session()
        assert sid1 == sid2


class TestInboundPresence:
    async def test_presence_updated_on_user_message(self) -> None:
        storage = _storage()
        sm = _sm(storage)
        await sm._update_presence(_msg("wechat", account_id="acc-1", ts="2026-07-15T12:00:00"))
        p = await storage.get_presence(OWNER_USER_ID)
        assert p["current_channel"] == "wechat"
        assert p["current_account_id"] == "acc-1"
        assert p["last_seen_at"] == "2026-07-15T12:00:00"
        assert p["channel_last_seen"]["wechat"] == "2026-07-15T12:00:00"

    async def test_presence_channel_last_seen_merges(self) -> None:
        storage = _storage()
        sm = _sm(storage)
        await sm._update_presence(_msg("web", ts="2026-07-15T11:00:00"))
        await sm._update_presence(_msg("wechat", account_id="acc-1", ts="2026-07-15T12:00:00"))
        p = await storage.get_presence(OWNER_USER_ID)
        # 最近活跃端是 wechat
        assert p["current_channel"] == "wechat"
        # 两个渠道的活跃时间都被记录
        assert set(p["channel_last_seen"].keys()) == {"web", "wechat"}
        assert p["channel_last_seen"]["web"] == "2026-07-15T11:00:00"

    async def test_presence_account_id_kept_when_same_channel(self) -> None:
        storage = _storage()
        sm = _sm(storage)
        await sm._update_presence(_msg("wechat", account_id="acc-1", ts="2026-07-15T12:00:00"))
        # 同渠道再次活跃但未携带 account_id（如系统补全）→ 沿用上次账号
        await sm._update_presence(_msg("wechat", account_id=None, ts="2026-07-15T12:10:00"))
        p = await storage.get_presence(OWNER_USER_ID)
        assert p["current_account_id"] == "acc-1"

    async def test_presence_records_platform_sender_id(self) -> None:
        """Presence 记录各渠道的平台发送者 ID（供推送回复路由）。"""
        storage = _storage()
        sm = _sm(storage)
        m = _msg("wechat", ts="2026-07-15T12:00:00")
        m.metadata["platform_sender_id"] = "wx_sender_123"
        await sm._update_presence(m)
        p = await storage.get_presence(OWNER_USER_ID)
        assert p["channel_user_ids"]["wechat"] == "wx_sender_123"

    async def test_system_message_does_not_update_presence(self) -> None:
        """系统事件（定时/主动触发）不应污染用户 Presence。"""
        storage = _storage()
        sm = _sm(storage)
        sys_msg = ChannelMessage(
            channel_type="scheduler", user_id=OWNER_USER_ID, session_id="",
            content="x", message_type="scheduled_trigger", timestamp="2026-07-15T12:00:00",
            workspace_id=GENERAL_WORKSPACE_ID,
        )
        await sm.process_input(sys_msg)
        # 未写入任何 presence（_update_presence 仅对真实用户消息调用）
        assert await storage.get_presence(OWNER_USER_ID) is None
        # 系统事件归入通用助手会话
        sess = await storage.get_session(sys_msg.session_id)
        assert sess["session_type"] == SESSION_TYPE_GENERAL
