"""
routing 层增强测试 — IntentResolver, SessionManager.

测试范围: 路由层核心功能 (补充 test_routing.py)
依赖: unittest.mock (Mock 依赖)
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.models.constants import GENERAL_SESSION_ID, OWNER_USER_ID, SESSION_TYPE_GENERAL
from crescent.models.intent import (
    IntentResult,
    IntentType,
    RunningTaskSummary,
    WaitingTaskSummary,
)
from crescent.routing.intent_resolver import IntentResolver
from crescent.routing.session_manager import SessionManager


# ── Fixtures ──


@pytest.fixture
def mock_llm_engine():
    """创建 Mock LLM Engine。

    `is_available()` 是同步方法，故基类用 MagicMock（AsyncMock 会返回协程对象，
    永远为真，既触发「coroutine was never awaited」告警，也让可用性判断失真），
    只有 `classify()` 是异步的。
    """
    llm = MagicMock()
    llm.is_available.return_value = True
    llm.classify = AsyncMock(return_value={"intent": "chat", "confidence": 0.85})
    return llm


@pytest.fixture
def intent_resolver(mock_llm_engine):
    """创建 IntentResolver 实例。"""
    config = {
        "intervention_keywords": ["停止", "停一下", "取消", "别用", "换个方式"],
    }
    return IntentResolver(llm_engine=mock_llm_engine, config=config)


@pytest.fixture
def mock_components():
    """创建 Mock 组件。"""
    storage = AsyncMock()
    # get_workspace 的返回值在 SessionManager 里被当 dict 消费（ws.get("permission_level")
    # 等，session_manager.py:958/990）。AsyncMock 的默认返回值仍是 AsyncMock，会在那里
    # 生成一个没人 await 的协程（既有告警），故显式给成 None = 工作区不存在。
    storage.get_workspace.return_value = None
    return {
        "chat_agent": AsyncMock(),
        "task_queue": AsyncMock(),
        "task_registry": MagicMock(),
        "storage_manager": storage,
        "event_bus": AsyncMock(),
        "llm_engine": AsyncMock(),
    }


# ── IntentResolver 规则引擎测试 ──


class TestIntentResolverRuleEngine:
    """IntentResolver 规则引擎测试用例。"""

    @pytest.mark.asyncio
    async def test_no_running_tasks_chat(self, intent_resolver):
        """测试无运行中任务 (闲聊)。"""
        result = await intent_resolver.resolve(
            "你好",
            running_tasks=[],
            session_context={"message_type": "user_text"},
        )

        assert result.intent == IntentType.CHAT
        assert result.confidence >= 0.8
        assert result.chat_content == "你好"

    @pytest.mark.asyncio
    async def test_no_running_tasks_task_like_input(self, intent_resolver):
        """测试无运行中任务 (任务型输入)：chat/new_task 已统一，规则层归 CHAT。"""
        result = await intent_resolver.resolve(
            "帮我读取那个文件",
            running_tasks=[],
            session_context={"message_type": "user_text"},
        )

        assert result.intent == IntentType.CHAT
        assert result.confidence >= 0.7
        assert "读取" in result.chat_content

    @pytest.mark.asyncio
    async def test_intervention_keywords(self, intent_resolver):
        """测试明确干预指令。"""
        running_task = RunningTaskSummary(
            task_id="task_001",
            description="整理会议纪要",
            current_loop=2,
            started_at="2026-01-01T10:00:00+00:00",
            recent_actions=[{"tool": "file_read"}],
        )

        result = await intent_resolver.resolve(
            "停止执行",
            running_tasks=[running_task],
            session_context={"message_type": "user_text"},
        )

        assert result.intent == IntentType.INTERVENTION
        assert result.confidence >= 0.8

    @pytest.mark.asyncio
    async def test_clear_task_description(self, intent_resolver):
        """测试任务型描述：统一入口下规则层归 CHAT。"""
        result = await intent_resolver.resolve(
            "帮我创建一个 Python 脚本",
            running_tasks=[],
            session_context={"message_type": "user_text"},
        )

        assert result.intent == IntentType.CHAT
        assert result.confidence >= 0.7

    @pytest.mark.asyncio
    async def test_short_chat(self, intent_resolver):
        """测试简短闲聊。"""
        result = await intent_resolver.resolve(
            "哈哈",
            running_tasks=[],
            session_context={"message_type": "user_text"},
        )

        assert result.intent == IntentType.CHAT
        assert result.confidence >= 0.6

    @pytest.mark.asyncio
    async def test_rule_cannot_determine(self, intent_resolver, mock_llm_engine):
        """测试规则无法确定 (触发 LLM 回退)。"""
        # 存在排队任务时输入可能是 modify/cancel_queued，规则层交 LLM 判定
        waiting_task = WaitingTaskSummary(task_id="w1", description="旧描述", position=1)
        mock_llm_engine.classify.return_value = {"action": "new_task", "confidence": 0.75}

        result = await intent_resolver.resolve(
            "这个事情我觉得有点奇怪你说是不是这样呢",
            running_tasks=[],
            session_context={"message_type": "user_text"},
            waiting_tasks=[waiting_task],
        )

        # Should fall back to LLM
        mock_llm_engine.classify.assert_called_once()
        assert result.intent == IntentType.NEW_TASK

    @pytest.mark.asyncio
    async def test_resolve_web_skips_query_status(self, intent_resolver):
        """Web 渠道不识别状态查询：'进度'落入聊天判定而非 QUERY_STATUS（渠道差异化）。"""
        running_task = RunningTaskSummary(
            task_id="task_001",
            description="整理会议纪要",
            current_loop=2,
            started_at="2026-01-01T10:00:00+00:00",
            recent_actions=[],
        )
        result = await intent_resolver.resolve(
            "任务进度",
            running_tasks=[running_task],
            session_context={"message_type": "user_text", "channel_type": "web"},
        )
        assert result.intent != IntentType.QUERY_STATUS

    @pytest.mark.asyncio
    async def test_resolve_im_keeps_query_status(self, intent_resolver):
        """IM 渠道保留状态查询（无流式交互，需经 query_status 确定）。"""
        running_task = RunningTaskSummary(
            task_id="task_001",
            description="整理会议纪要",
            current_loop=2,
            started_at="2026-01-01T10:00:00+00:00",
            recent_actions=[],
        )
        result = await intent_resolver.resolve(
            "任务进度",
            running_tasks=[running_task],
            session_context={"message_type": "user_text", "channel_type": "qq"},
        )
        assert result.intent == IntentType.QUERY_STATUS

    @pytest.mark.asyncio
    async def test_resolve_web_llm_prompt_excludes_query_status(
        self, intent_resolver, mock_llm_engine
    ):
        """Web 渠道 LLM 回退 prompt 的 action 列表不含 query_status。"""
        waiting_task = WaitingTaskSummary(task_id="w1", description="旧描述", position=1)
        # 存在排队任务 → 规则层交 LLM 判定（modify/cancel_queued 或新任务）
        await intent_resolver.resolve(
            "这个问题比较复杂我觉得值得继续深入探讨一下背景",
            running_tasks=[],
            session_context={"message_type": "user_text", "channel_type": "web"},
            waiting_tasks=[waiting_task],
        )
        mock_llm_engine.classify.assert_called_once()
        prompt = mock_llm_engine.classify.call_args.args[0]
        assert "query_status" not in prompt


# ── IntentResolver 干预目标定位测试 ──


class TestIntentResolverInterventionTarget:
    """IntentResolver 干预目标定位测试用例。"""

    @pytest.mark.asyncio
    async def test_single_running_task(self, intent_resolver):
        """测试单个运行中任务 (直接定位)。"""
        running_task = RunningTaskSummary(
            task_id="task_001",
            description="整理会议纪要",
            current_loop=1,
            started_at="2026-01-01T10:00:00+00:00",
            recent_actions=[],
        )

        result = await intent_resolver.resolve(
            "停止执行",
            running_tasks=[running_task],
            session_context={"message_type": "user_text"},
        )

        assert result.intent == IntentType.INTERVENTION
        assert result.target_task_id == "task_001"
        assert result.confidence >= 0.9  # 规则匹配单任务目标

    @pytest.mark.asyncio
    async def test_rule_match_task_id(self, intent_resolver):
        """测试规则匹配 (任务 ID)。"""
        tasks = [
            RunningTaskSummary(
                task_id="abc-123",
                description="任务A",
                current_loop=1,
                started_at="2026-01-01T10:00:00+00:00",
                recent_actions=[],
            ),
            RunningTaskSummary(
                task_id="def-456",
                description="任务B",
                current_loop=1,
                started_at="2026-01-01T10:00:00+00:00",
                recent_actions=[],
            ),
        ]

        result = await intent_resolver.resolve(
            "停止任务 abc-123",
            running_tasks=tasks,
            session_context={"message_type": "user_text"},
        )

        assert result.target_task_id == "abc-123"

    @pytest.mark.asyncio
    async def test_rule_match_description_keyword(self, intent_resolver):
        """测试规则匹配 (描述关键词)。"""
        tasks = [
            RunningTaskSummary(
                task_id="task_001",
                description="整理会议纪要",
                current_loop=1,
                started_at="2026-01-01T10:00:00+00:00",
                recent_actions=[],
            ),
            RunningTaskSummary(
                task_id="task_002",
                description="查询快递信息",
                current_loop=1,
                started_at="2026-01-01T10:00:00+00:00",
                recent_actions=[],
            ),
        ]

        result = await intent_resolver.resolve(
            "停止整理会议纪要",
            running_tasks=tasks,
            session_context={"message_type": "user_text"},
        )

        assert result.target_task_id == "task_001"

    @pytest.mark.asyncio
    async def test_llm_infer_target(self, intent_resolver, mock_llm_engine):
        """测试 LLM 推理干预目标。"""
        mock_llm_engine.classify.return_value = {
            "target_task_id": "task_002",
            "confidence": 0.9,
        }

        tasks = [
            RunningTaskSummary(
                task_id="task_001",
                description="整理会议纪要",
                current_loop=2,
                started_at="2026-01-01T10:00:00+00:00",
                recent_actions=[{"tool": "file_read"}, {"tool": "parse_doc"}],
            ),
            RunningTaskSummary(
                task_id="task_002",
                description="查询快递信息",
                current_loop=1,
                started_at="2026-01-01T10:05:00+00:00",
                recent_actions=[{"tool": "web_search"}],
            ),
        ]

        result = await intent_resolver.resolve(
            "别用 web_search 了",
            running_tasks=tasks,
            session_context={"message_type": "user_text"},
        )

        assert result.target_task_id == "task_002"
        assert result.confidence >= 0.8

    @pytest.mark.asyncio
    async def test_cannot_determine_target(self, intent_resolver, mock_llm_engine):
        """测试无法确定干预目标 (需要用户确认)。"""
        mock_llm_engine.classify.return_value = {
            "target_task_id": None,
            "confidence": 0.3,
        }

        tasks = [
            RunningTaskSummary(
                task_id="task_001",
                description="任务A",
                current_loop=1,
                started_at="2026-01-01T10:00:00+00:00",
                recent_actions=[],
            ),
            RunningTaskSummary(
                task_id="task_002",
                description="任务B",
                current_loop=1,
                started_at="2026-01-01T10:00:00+00:00",
                recent_actions=[],
            ),
        ]

        result = await intent_resolver.resolve(
            "停一下",
            running_tasks=tasks,
            session_context={"message_type": "user_text"},
        )

        assert result.need_confirm is True
        assert result.metadata is not None
        assert "candidates" in result.metadata


# ── IntentResolver 系统事件测试 ──


class TestSessionManager:
    """SessionManager 测试用例 (使用 Mock 组件)。"""

    @pytest.mark.asyncio
    async def test_create_session(self, mock_components):
        """测试创建新会话。"""
        mock_components["storage_manager"].list_sessions.return_value = []
        mock_components["storage_manager"].update_session = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=IntentResolver(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=mock_components["storage_manager"],
            event_bus=mock_components["event_bus"],
        )

        session_id = await session_manager.create_session(
            "user1", workspace_id="default", channel_type="web"
        )
        assert session_id is not None
        assert len(session_id) > 0

    @pytest.mark.asyncio
    async def test_resolve_general_session_reuse(self, mock_components):
        """测试复用现有通用助手会话（固定 ID）。"""
        existing_session = {
            "session_id": GENERAL_SESSION_ID,
            "user_id": OWNER_USER_ID,
            "status": "active",
            "session_type": SESSION_TYPE_GENERAL,
            "last_active_at": "2026-01-01T10:00:00+00:00",
        }
        mock_components["storage_manager"].get_session.return_value = existing_session

        session_manager = SessionManager(
            intent_resolver=IntentResolver(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=mock_components["storage_manager"],
            event_bus=mock_components["event_bus"],
        )

        session_id = await session_manager._resolve_general_session()
        assert session_id == GENERAL_SESSION_ID

    @pytest.mark.asyncio
    async def test_process_input_multimodal_reject(self, mock_components):
        """测试多模态拒绝 (模型不支持图片)。"""
        from crescent.models.message import ChannelMessage

        session_manager = SessionManager(
            intent_resolver=IntentResolver(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=mock_components["storage_manager"],
            event_bus=mock_components["event_bus"],
            llm_engine=mock_components["llm_engine"],
        )
        # supports_multimodal 为同步方法，需用 MagicMock 返回纯 bool（AsyncMock 会返回协程）
        mock_components["llm_engine"].supports_multimodal = MagicMock(return_value=False)

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="",
            content="测试消息",
            workspace_id="general",
            images=["image1.jpg"],
        )

        result = await session_manager.process_input(message)
        assert result.type == "error"
        assert "不支持图片" in result.content

    @pytest.mark.asyncio
    async def test_save_message_and_response(self, mock_components):
        """测试消息持久化。"""
        from crescent.models.message import ChannelMessage, ChannelResponse
        from crescent.models.process import ProcessResult

        mock_components["storage_manager"].append_session_message = AsyncMock()
        mock_components["storage_manager"].update_session = AsyncMock()
        mock_components["storage_manager"].get_session.return_value = {
            "session_id": "session1",
            "message_count": 0,
        }

        session_manager = SessionManager(
            intent_resolver=IntentResolver(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=mock_components["storage_manager"],
            event_bus=mock_components["event_bus"],
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="session1",
            content="测试消息",
            workspace_id="default",
        )

        await session_manager._save_message(message)
        mock_components["storage_manager"].append_session_message.assert_called_once()

        result = ProcessResult(type="chat_response", content="测试回复")
        await session_manager._save_response("session1", result)
        assert mock_components["storage_manager"].append_session_message.call_count == 2

    @pytest.mark.asyncio
    async def test_task_submitted_not_persisted(self, mock_components):
        """task_submitted 是异步回执而非对话内容：不落盘、不计数、不刷活跃时间。"""
        from crescent.models.message import ChannelMessage
        from crescent.models.process import ProcessResult

        storage = mock_components["storage_manager"]
        storage.append_session_message = AsyncMock()
        storage.update_session = AsyncMock()
        storage.increment_message_count = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=IntentResolver(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        result = await session_manager._finalize_result(
            ChannelMessage(
                channel_type="qq",
                user_id="user1",
                session_id="session1",
                content="帮我看看这个",
                workspace_id="default",
            ),
            ProcessResult(
                type="task_submitted", content="任务已提交，开始执行", task_id="t1"
            ),
        )

        # 返回值必须保持原样：channels/service._on_inbound 与前端即时卡片都靠它分流
        assert result.type == "task_submitted"
        # session_id 仍要回填，推送路由依赖它
        assert result.session_id == "session1"
        storage.append_session_message.assert_not_called()
        storage.increment_message_count.assert_not_called()
        storage.update_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_input_task_submitted_writes_only_user_row(self, mock_components):
        """IM 闲聊走 TaskQueue：会话里只留用户行，没有「任务已提交」占位行。

        占位行缺 ``workspace_id``，落盘会让 conversation.get_session_context_info 的
        倒序扫描取不到工作区（上下文长度显示 0）。
        """
        from crescent.models.message import ChannelMessage

        intent_resolver = AsyncMock()
        intent_resolver.resolve.return_value = IntentResult(
            intent=IntentType.CHAT, confidence=0.9, chat_content="闲聊内容"
        )
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_queue"].submit = AsyncMock(
            return_value={"status": "running", "task_id": "x1", "position": 1}
        )
        mock_components["task_registry"].get_running_tasks.return_value = []
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "channel_qq", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}

        session_manager = SessionManager(
            intent_resolver=intent_resolver,
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        result = await session_manager.process_input(
            ChannelMessage(
                channel_type="qq",
                user_id="user1",
                session_id="channel_qq",
                content="闲聊内容",
                workspace_id="general",
            )
        )

        assert result.type == "task_submitted"
        rows = [c.args[1] for c in storage.append_session_message.await_args_list]
        assert len(rows) == 1
        assert rows[0]["role"] == "user"
        assert rows[0]["workspace_id"] == "general"
        assert all(row.get("type") != "task_submitted" for row in rows)
        # 计数与物理行数成对维护（只写 1 行就只该 +1）
        assert storage.increment_message_count.await_count == 1

    @pytest.mark.asyncio
    async def test_slash_command_persist_order(self, mock_components):
        """斜杠指令落盘顺序：用户消息先于助手响应（JSONL 追加序即历史展示序）。"""
        from crescent.models.message import ChannelMessage
        from crescent.models.process import ProcessResult

        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.append_session_message = AsyncMock()
        storage.get_presence.return_value = {}
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_registry"].get_running_tasks.return_value = []

        slash_resolver = AsyncMock()
        slash_resolver.resolve.return_value = ProcessResult(
            type="slash_reply", content="可用指令列表"
        )

        session_manager = SessionManager(
            intent_resolver=AsyncMock(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
            slash_resolver=slash_resolver,
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="/help",
            workspace_id="default",
        )
        result = await session_manager.process_input(message)
        assert result.type == "slash_reply"

        appended = [c.args[1] for c in storage.append_session_message.await_args_list]
        assert [m["role"] for m in appended] == ["user", "assistant"]
        assert appended[0]["content"] == "/help"

    @pytest.mark.asyncio
    async def test_query_status_not_saved_to_history(self, mock_components):
        """查询消息不入会话历史：落盘在意图解析后判定（P1 修复回归）。"""
        from crescent.models.message import ChannelMessage

        intent_resolver = AsyncMock()
        intent_resolver.resolve.return_value = IntentResult(
            intent=IntentType.QUERY_STATUS,
            confidence=0.9,
            metadata={"reply": "当前没有正在执行或排队中的任务。"},
        )
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.append_session_message = AsyncMock()
        storage.append_status_query = AsyncMock()
        storage.get_presence.return_value = {}
        # get_waiting_for_session 是同步方法，需用 MagicMock（AsyncMock 会返回 coroutine）
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_registry"].get_running_tasks.return_value = []

        session_manager = SessionManager(
            intent_resolver=intent_resolver,
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="当前任务状态",
            workspace_id="default",
        )
        result = await session_manager.process_input(message)

        assert result.type == "query_status"
        # 查询问答不入会话历史（用户消息与响应均不落盘 session_messages）
        storage.append_session_message.assert_not_called()
        # 但后台留档 status_queries.jsonl
        storage.append_status_query.assert_called_once()

    @pytest.mark.asyncio
    async def test_system_event_priority(self, mock_components):
        """系统事件优先级：仅定时触发=0 插队，主动消息=1 普通排队（P2 修复回归）。"""
        from crescent.models.message import ChannelMessage

        submitted: list = []

        async def fake_submit(entry):
            submitted.append(entry)
            return {"status": "running", "task_id": entry.task_id}

        mock_components["task_queue"].submit = fake_submit
        # get_waiting_for_session 是同步方法，需用 MagicMock（AsyncMock 会返回 coroutine）
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": GENERAL_SESSION_ID, "status": "active", "workspace_id": "general",
        }

        session_manager = SessionManager(
            intent_resolver=IntentResolver(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        for msg_type in ("scheduled_trigger", "proactive_message"):
            message = ChannelMessage(
                channel_type="web",
                user_id="user1",
                session_id="",
                content="系统消息",
                message_type=msg_type,
                workspace_id="general",
            )
            await session_manager.process_input(message)

        # 定时触发插队（priority=0），主动消息按普通优先级入队
        assert [e.priority for e in submitted] == [0, 1]

    @pytest.mark.asyncio
    async def test_modify_queued_session_ownership(self, mock_components):
        """modify_queued 会话归属校验：跨会话拒绝、本会话放行（P1 修复回归）。"""
        from crescent.models.message import ChannelMessage

        intent_resolver = AsyncMock()
        intent_resolver.resolve.return_value = IntentResult(
            intent=IntentType.MODIFY_QUEUED,
            confidence=0.9,
            target_task_id="w1",
            task_description="新描述",
        )
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        mock_components["task_registry"].get_running_tasks.return_value = []

        def fake_get_waiting(session_id: str):
            if session_id == "s1":
                return [WaitingTaskSummary(task_id="w1", description="旧描述", position=1)]
            return []

        mock_components["task_queue"].get_waiting_for_session = MagicMock(
            side_effect=fake_get_waiting
        )

        session_manager = SessionManager(
            intent_resolver=intent_resolver,
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        # 本会话任务 → 放行并调用 update_waiting_task
        msg_own = ChannelMessage(
            channel_type="web", user_id="user1", session_id="s1", content="修改排队任务 w1",
            workspace_id="default",
        )
        r_own = await session_manager.process_input(msg_own)
        assert r_own.type == "queued_task_modified"
        mock_components["task_queue"].update_waiting_task.assert_awaited_once_with(
            "w1", "新描述"
        )

        # 跨会话任务 → 拒绝且不触碰任务队列
        mock_components["task_queue"].update_waiting_task.reset_mock()
        msg_cross = ChannelMessage(
            channel_type="web", user_id="user2", session_id="s2", content="修改排队任务 w1",
            workspace_id="default",
        )
        r_cross = await session_manager.process_input(msg_cross)
        assert r_cross.type == "queued_task_op_failed"
        assert "未找到本会话" in r_cross.content
        mock_components["task_queue"].update_waiting_task.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancel_queued_session_ownership(self, mock_components):
        """cancel_queued 会话归属校验：跨会话拒绝、本会话放行（P1 修复回归）。"""
        from crescent.models.message import ChannelMessage

        intent_resolver = AsyncMock()
        intent_resolver.resolve.return_value = IntentResult(
            intent=IntentType.CANCEL_QUEUED,
            confidence=0.9,
            target_task_id="w1",
        )
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        mock_components["task_registry"].get_running_tasks.return_value = []

        def fake_get_waiting(session_id: str):
            if session_id == "s1":
                return [WaitingTaskSummary(task_id="w1", description="旧描述", position=1)]
            return []

        mock_components["task_queue"].get_waiting_for_session = MagicMock(
            side_effect=fake_get_waiting
        )

        session_manager = SessionManager(
            intent_resolver=intent_resolver,
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        # 本会话任务 → 放行并调用 cancel_task
        msg_own = ChannelMessage(
            channel_type="web", user_id="user1", session_id="s1", content="删除排队任务 w1",
            workspace_id="default",
        )
        r_own = await session_manager.process_input(msg_own)
        assert r_own.type == "queued_task_cancelled"
        mock_components["task_queue"].cancel_task.assert_awaited_once_with("w1")

        # 跨会话任务 → 拒绝且不触碰任务队列
        mock_components["task_queue"].cancel_task.reset_mock()
        msg_cross = ChannelMessage(
            channel_type="web", user_id="user2", session_id="s2", content="删除排队任务 w1",
            workspace_id="default",
        )
        r_cross = await session_manager.process_input(msg_cross)
        assert r_cross.type == "queued_task_op_failed"
        assert "未找到本会话" in r_cross.content
        mock_components["task_queue"].cancel_task.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_web_intervention_guidance(self, mock_components):
        """Web 干预直达：metadata 标记 + 归属通过 → 指导型干预推入队列并落盘。"""
        from crescent.models.message import ChannelMessage

        mock_components["task_queue"].get_session_running_task = MagicMock(return_value="t1")
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_registry"].get_running_tasks.return_value = []
        mock_components["task_registry"].get_task.return_value = MagicMock(
            intervention_queue=MagicMock()
        )
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        storage.append_session_message = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=AsyncMock(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="换个方式处理",
            workspace_id="default",
            metadata={"intervention_target": "t1"},
        )
        result = await session_manager.process_input(message)

        assert result.type == "intervention_applied"
        assert result.target_task_id == "t1"
        # 指导型干预推入目标任务的 InterventionQueue（归属校验 + 推送各查一次 registry）
        mock_components["task_registry"].get_task.assert_called_with("t1")
        # 干预指令与干预结果均落盘（历史可见）
        assert storage.append_session_message.call_count == 2

    @pytest.mark.asyncio
    async def test_web_intervention_cancel(self, mock_components):
        """Web 干预直达：取消型关键词 → 终止任务（task_cancelled）。"""
        from crescent.models.message import ChannelMessage

        mock_components["task_queue"].get_session_running_task = MagicMock(return_value="t1")
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_queue"].cancel_task = AsyncMock(return_value=True)
        mock_components["task_registry"].get_running_tasks.return_value = []
        mock_components["task_registry"].get_task.return_value = MagicMock(
            intervention_queue=AsyncMock()
        )
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        storage.append_session_message = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=AsyncMock(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="停止",
            workspace_id="default",
            metadata={"intervention_target": "t1"},
        )
        result = await session_manager.process_input(message)

        assert result.type == "task_cancelled"
        mock_components["task_queue"].cancel_task.assert_awaited_once_with("t1")
        # 取消型路径仅归属校验查一次 registry（未进入推送路径的二次查询）
        assert mock_components["task_registry"].get_task.call_count == 1

    @pytest.mark.asyncio
    async def test_web_intervention_wrong_session(self, mock_components):
        """Web 干预归属校验：目标不是本会话运行任务 → 拒绝且不落盘。"""
        from crescent.models.message import ChannelMessage

        mock_components["task_queue"].get_session_running_task = MagicMock(return_value="t_other")
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_registry"].get_running_tasks.return_value = []
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        storage.append_session_message = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=AsyncMock(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="换个方式处理",
            workspace_id="default",
            metadata={"intervention_target": "t1"},
        )
        result = await session_manager.process_input(message)

        assert result.type == "intervention_failed"
        mock_components["task_registry"].get_task.assert_not_called()
        storage.append_session_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_web_intervention_target_not_found(self, mock_components):
        """Web 干预目标不在注册表（已完成/不存在）→ 失败提示。"""
        from crescent.models.message import ChannelMessage

        mock_components["task_queue"].get_session_running_task = MagicMock(return_value="t1")
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_registry"].get_running_tasks.return_value = []
        mock_components["task_registry"].get_task.return_value = None
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        storage.append_session_message = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=AsyncMock(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="换个方式处理",
            workspace_id="default",
            metadata={"intervention_target": "t1"},
        )
        result = await session_manager.process_input(message)
        assert result.type == "intervention_failed"
        storage.append_session_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_web_intervention_ignored_non_web(self, mock_components):
        """非 Web 渠道携带 intervention_target 标记 → 忽略标记走正常意图解析（IM 不受影响）。"""
        from crescent.models.message import ChannelMessage

        intent_resolver = AsyncMock()
        intent_resolver.resolve.return_value = IntentResult(
            intent=IntentType.CHAT, confidence=0.9, chat_content="闲聊内容"
        )
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_queue"].submit = AsyncMock(
            return_value={"status": "running", "task_id": "x1", "position": 1}
        )
        mock_components["task_registry"].get_running_tasks.return_value = []
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}

        session_manager = SessionManager(
            intent_resolver=intent_resolver,
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
        )

        message = ChannelMessage(
            channel_type="qq",
            user_id="user1",
            session_id="s1",
            content="闲聊内容",
            workspace_id="general",
            metadata={"intervention_target": "t1"},
        )
        result = await session_manager.process_input(message)

        # 标记被忽略：意图解析照常执行，消息按 CHAT 走任务队列
        intent_resolver.resolve.assert_awaited_once()
        assert result.type == "task_submitted"

    @pytest.mark.asyncio
    async def test_web_intervention_stream_guidance(self, mock_components):
        """Web 干预归属渠道分源：流式任务不占门闩，命中活跃流请求 → 放行。"""
        from crescent.models.message import ChannelMessage

        # 门闩为空（流式任务不提交 TaskQueue），归属由活跃流请求判定
        mock_components["task_queue"].get_session_running_task = MagicMock(return_value=None)
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_registry"].get_running_tasks.return_value = []
        mock_components["task_registry"].get_task.return_value = MagicMock(
            intervention_queue=MagicMock()
        )
        stream_manager = MagicMock()
        stream_manager.get_active_request_for_task = MagicMock(return_value="req-1")
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        storage.append_session_message = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=AsyncMock(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
            stream_manager=stream_manager,
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="换个方式处理",
            workspace_id="default",
            metadata={"intervention_target": "t1"},
        )
        result = await session_manager.process_input(message)

        assert result.type == "intervention_applied"
        stream_manager.get_active_request_for_task.assert_called_once_with("s1", "t1")
        storage.append_session_message.assert_called()

    @pytest.mark.asyncio
    async def test_web_intervention_stream_cancel(self, mock_components):
        """Web 取消型干预命中流式任务 → 经 stream_manager 取消流而非 task_queue。"""
        from crescent.models.message import ChannelMessage

        mock_components["task_queue"].get_session_running_task = MagicMock(return_value=None)
        mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
        mock_components["task_queue"].cancel_task = AsyncMock(return_value=True)
        mock_components["task_registry"].get_running_tasks.return_value = []
        mock_components["task_registry"].get_task.return_value = MagicMock(
            intervention_queue=MagicMock()
        )
        stream_manager = MagicMock()
        stream_manager.get_active_request_for_task = MagicMock(return_value="req-1")
        stream_manager.cancel = AsyncMock(return_value=True)
        storage = mock_components["storage_manager"]
        storage.get_session.return_value = {
            "session_id": "s1", "status": "active", "workspace_id": "default",
        }
        storage.get_presence.return_value = {}
        storage.append_session_message = AsyncMock()

        session_manager = SessionManager(
            intent_resolver=AsyncMock(),
            task_queue=mock_components["task_queue"],
            task_registry=mock_components["task_registry"],
            storage_manager=storage,
            event_bus=mock_components["event_bus"],
            stream_manager=stream_manager,
        )

        message = ChannelMessage(
            channel_type="web",
            user_id="user1",
            session_id="s1",
            content="停止",
            workspace_id="default",
            metadata={"intervention_target": "t1"},
        )
        result = await session_manager.process_input(message)

        assert result.type == "task_cancelled"
        stream_manager.cancel.assert_awaited_once_with("req-1")
        mock_components["task_queue"].cancel_task.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_im_intervention_ownership(self, mock_components):
        """IM 渠道意图解析干预归属校验（渠道分源）：门闩命中放行，未命中退回候选。"""
        from crescent.models.message import ChannelMessage

        def make_manager(running_task_id):
            intent_resolver = AsyncMock()
            intent_resolver.resolve.return_value = IntentResult(
                intent=IntentType.INTERVENTION,
                confidence=0.9,
                target_task_id="t1",
            )
            mock_components["task_queue"].get_session_running_task = MagicMock(
                return_value=running_task_id
            )
            mock_components["task_queue"].get_waiting_for_session = MagicMock(return_value=[])
            mock_components["task_registry"].get_running_tasks.return_value = []
            mock_components["task_registry"].get_task.return_value = MagicMock(
                intervention_queue=MagicMock()
            )
            storage = mock_components["storage_manager"]
            storage.get_session.return_value = {
                "session_id": "s1", "status": "active", "workspace_id": "default",
            }
            storage.get_presence.return_value = {}
            storage.append_session_message = AsyncMock()
            return SessionManager(
                intent_resolver=intent_resolver,
                task_queue=mock_components["task_queue"],
                task_registry=mock_components["task_registry"],
                storage_manager=storage,
                event_bus=mock_components["event_bus"],
            )

        message = ChannelMessage(
            channel_type="qq",
            user_id="user1",
            session_id="s1",
            content="换个方式处理",
            workspace_id="general",
        )

        # 门闩持有者即目标 → 放行并推送干预
        own = await make_manager("t1").process_input(message)
        assert own.type == "intervention_applied"
        assert own.target_task_id == "t1"

        # 门闩为空/他任务（目标已失效或跨会话）→ 拒绝并退回候选列表，不推送
        mock_components["task_registry"].get_task.reset_mock()
        rejected = await make_manager(None).process_input(message)
        assert rejected.type == "intervention_target_query"
        mock_components["task_registry"].get_task.assert_not_called()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
