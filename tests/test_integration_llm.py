"""端到端功能验证测试 — 真实 LLM 调用。

验证从配置加载 → LLM 引擎 → ChatAgent → SessionManager 的完整链路。
需要有效的 SiliconFlow API Key 才能运行。

运行方式:
    .venv/bin/python -m pytest tests/test_integration_llm.py -v -s

如果 API 不可用，测试会自动 skip（不视为失败）。
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

import pytest

from crescent.core.config_manager import ConfigManager
from crescent.core.event_bus import EventBus
from crescent.core.llm_engine import LLMEngine
from crescent.models.context import ChatMessage
from crescent.models.message import ChannelMessage

# 项目根目录
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ── Fixtures（同步组件使用 module scope，异步组件在测试中自行创建） ──


@pytest.fixture(scope="module")
def config() -> ConfigManager:
    """加载真实配置。"""
    cfg = ConfigManager(str(_PROJECT_ROOT / "config" / "global_config.yaml"))
    cfg.load()
    return cfg


@pytest.fixture(scope="module")
def temp_data_dir():
    """临时数据目录，测试结束后清理。"""
    d = tempfile.mkdtemp(prefix="crescent_test_")
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(scope="module")
def storage_manager(temp_data_dir: str):
    """基于临时目录的 StorageManager。"""
    from crescent.storage.file_stores import FileAppendStore, FileStateStore
    from crescent.storage.storage_manager import StorageManager

    state_store = FileStateStore(temp_data_dir)
    append_store = FileAppendStore(temp_data_dir)
    return StorageManager(state_store, append_store, base_dir=temp_data_dir)


# ── 辅助函数 ──────────────────────────────────────────────────────


def _skip_if_no_api(config: ConfigManager):
    """如果 API Key 未配置则跳过测试。"""
    api_key = config.get("llm.api_key", "")
    if not api_key:
        pytest.skip("SiliconFlow API Key 未配置，跳过 LLM 集成测试")


async def _create_engine(config: ConfigManager) -> LLMEngine:
    """创建并初始化 LLM 引擎（每个测试独立实例，避免事件循环冲突）。"""
    engine = LLMEngine(config)
    await engine.initialize()
    return engine


async def _close_engine(engine: LLMEngine):
    """安全关闭 LLM 引擎的 httpx 客户端。"""
    provider = engine.get_active_provider()
    if provider and hasattr(provider, '_client'):
        try:
            await provider._client.aclose()
        except Exception:
            pass


def _build_components(config, llm_engine, storage_manager, event_bus):
    """构建完整组件栈（用于 SessionManager E2E 测试）。"""
    from crescent.capability.context.context_manager import ContextManager
    from crescent.capability.context.memory_store import MemoryStore
    from crescent.capability.skill.skill_manager import SkillManager
    from crescent.capability.tool.tool_filter import ToolFilter
    from crescent.capability.tool.tool_manager import ToolManager
    from crescent.capability.tool.tool_registry import ToolRegistry
    from crescent.execution.chat_agent import ChatAgent
    from crescent.execution.task_queue import TaskQueue
    from crescent.execution.task_registry import TaskRegistry
    from crescent.routing.intent_resolver import IntentResolver
    from crescent.routing.session_manager import SessionManager
    from crescent.storage.image_storage import ImageStorage

    base_dir = storage_manager._base_dir
    image_storage = ImageStorage(Path(base_dir))
    memory_store = MemoryStore()
    tool_registry = ToolRegistry()
    tool_filter = ToolFilter(tool_registry)
    tool_manager = ToolManager(
        tool_registry, tool_filter, event_bus,
        data_dir=base_dir, storage_manager=storage_manager,
        image_storage=image_storage,
    )
    skill_manager = SkillManager(["skills"], event_bus)
    context_manager = ContextManager(
        storage_manager, memory_store,
        skill_manager, tool_manager,
        image_storage=image_storage,
        supports_multimodal=config.supports_multimodal(),
    )
    chat_agent = ChatAgent(llm_engine, context_manager, event_bus)
    task_registry = TaskRegistry()
    task_queue = TaskQueue(storage_manager, event_bus, max_concurrent=3)
    intent_resolver = IntentResolver(llm_engine=llm_engine, config=config.get_intent_config())
    session_mgr = SessionManager(
        intent_resolver=intent_resolver, chat_agent=chat_agent,
        task_queue=task_queue, task_registry=task_registry,
        storage_manager=storage_manager, event_bus=event_bus,
        llm_engine=llm_engine,
    )
    return session_mgr, chat_agent, context_manager


# ── 测试 1: LLM 非流式调用 ───────────────────────────────────────


class TestLLMNonStream:
    """验证 LLM Provider 非流式 chat 调用。"""

    @pytest.mark.asyncio
    async def test_basic_chat(self, config: ConfigManager):
        """基础非流式对话调用。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            messages = [
                ChatMessage(role="system", content="你是一个友好的助手，请用一句话回答。"),
                ChatMessage(role="user", content="你好，请用一句话介绍你自己。"),
            ]
            t0 = time.monotonic()
            response = await engine.chat(messages, stream=False, purpose="agent_loop")
            elapsed = time.monotonic() - t0

            assert isinstance(response, str), f"期望 str 类型，实际: {type(response)}"
            assert len(response) > 0, "LLM 返回空字符串"
            print(f"\n[非流式] 响应({elapsed:.2f}s, {len(response)}字): {response[:200]}")
        finally:
            await _close_engine(engine)

    @pytest.mark.asyncio
    async def test_multi_turn_chat(self, config: ConfigManager):
        """多轮对话调用。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            messages = [
                ChatMessage(role="system", content="你是一个数学助手，请简洁回答。"),
                ChatMessage(role="user", content="2+3等于多少？"),
                ChatMessage(role="assistant", content="2+3=5"),
                ChatMessage(role="user", content="那再乘以2呢？"),
            ]
            response = await engine.chat(messages, stream=False, purpose="agent_loop")

            assert isinstance(response, str)
            assert len(response) > 0
            print(f"\n[多轮对话] 响应: {response[:200]}")
        finally:
            await _close_engine(engine)


# ── 测试 2: LLM 流式调用 ─────────────────────────────────────────


class TestLLMStream:
    """验证 LLM Provider 流式 chat 调用。"""

    @pytest.mark.asyncio
    async def test_stream_chat(self, config: ConfigManager):
        """流式对话调用。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            messages = [
                ChatMessage(role="system", content="你是一个友好的助手。"),
                ChatMessage(role="user", content="请用三句话介绍月亮。"),
            ]
            t0 = time.monotonic()
            result = await engine.chat(messages, stream=True, purpose="agent_loop")

            chunks = []
            async for chunk in result:
                chunks.append(chunk)

            elapsed = time.monotonic() - t0
            full_text = "".join(chunks)

            assert len(chunks) > 0, "流式调用没有返回任何 chunk"
            assert len(full_text) > 0, "流式调用拼接后为空"
            print(f"\n[流式] 响应({elapsed:.2f}s, {len(chunks)} chunks, {len(full_text)}字): {full_text[:200]}")
        finally:
            await _close_engine(engine)


# ── 测试 3: LLM 分类调用 ─────────────────────────────────────────


class TestLLMClassify:
    """验证 LLM Provider classify 分类调用。"""

    @pytest.mark.asyncio
    async def test_basic_classify(self, config: ConfigManager):
        """基础分类调用。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            prompt = (
                '请判断以下用户输入的意图类型。'
                '可选类型: chat（闲聊对话）、new_task（新任务请求）。'
                '请返回 JSON 格式: {"intent": "chat|new_task", "confidence": 0.0-1.0}\n'
                '用户输入: 你好啊，今天天气怎么样？'
            )
            t0 = time.monotonic()
            result = await engine.classify(prompt)
            elapsed = time.monotonic() - t0

            assert isinstance(result, dict), f"期望 dict，实际: {type(result)}"
            assert "intent" in result, f"结果缺少 intent 字段: {result}"
            assert result["intent"] in ("chat", "new_task", "intervention"), f"未知意图: {result['intent']}"
            print(f"\n[分类] 结果({elapsed:.2f}s): {result}")
        finally:
            await _close_engine(engine)

    @pytest.mark.asyncio
    async def test_task_classify(self, config: ConfigManager):
        """任务意图分类。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            prompt = (
                '请判断以下用户输入的意图类型。'
                '可选类型: chat（闲聊对话）、new_task（新任务请求）。'
                '请返回 JSON 格式: {"intent": "chat|new_task", "confidence": 0.0-1.0}\n'
                '用户输入: 帮我写一个Python脚本，把CSV文件转换为JSON格式'
            )
            result = await engine.classify(prompt)

            assert isinstance(result, dict)
            assert "intent" in result
            print(f"\n[任务分类] 结果: {result}")
        finally:
            await _close_engine(engine)


# ── 测试 4: LLMEngine 健康检查 ───────────────────────────────────


class TestLLMEngineHealth:
    """验证 LLMEngine 基础功能。"""

    @pytest.mark.asyncio
    async def test_provider_initialized(self, config: ConfigManager):
        """Provider 已正确初始化。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            provider = engine.get_active_provider()
            assert provider is not None, "LLM Provider 未初始化"
            model = provider.get_model_name()
            assert len(model) > 0, "模型名称为空"
            print(f"\n[Provider] 模型: {model}, 可用: {provider.is_available()}")
        finally:
            await _close_engine(engine)

    @pytest.mark.asyncio
    async def test_is_available(self, config: ConfigManager):
        """is_available 返回 True。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            assert engine.is_available(), "LLMEngine 不可用"
        finally:
            await _close_engine(engine)

    @pytest.mark.asyncio
    async def test_supports_content_type(self, config: ConfigManager):
        """内容类型检查。"""
        _skip_if_no_api(config)
        engine = await _create_engine(config)
        try:
            assert engine.supports_content_type("text"), "应支持 text"
            supports_mm = config.supports_multimodal()
            assert engine.supports_multimodal() == supports_mm
        finally:
            await _close_engine(engine)

# ── 测试 6: IntentResolver 规则分类（无需 LLM） ──────────────────

class TestIntentResolverRules:
    """验证 IntentResolver 规则引擎分类（不需要 LLM）。"""

    @pytest.mark.asyncio
    async def test_chat_intent(self, config: ConfigManager):
        """短文本 → CHAT 意图。"""
        from crescent.routing.intent_resolver import IntentResolver

        resolver = IntentResolver(config=config.get_intent_config())
        result = await resolver.resolve("你好", [], {"message_type": "user_text"})
        assert result.intent.value == "chat", f"期望 chat，实际: {result.intent.value}"
        print(f"\n[规则-闲聊] intent={result.intent.value}, confidence={result.confidence}")

    @pytest.mark.asyncio
    async def test_task_intent(self, config: ConfigManager):
        """任务请求：chat/new_task 已统一走 TaskAgent 入口，规则层归 CHAT。"""
        from crescent.routing.intent_resolver import IntentResolver

        resolver = IntentResolver(config=config.get_intent_config())
        result = await resolver.resolve(
            "帮我写一个Python脚本，把CSV转换为JSON",
            [], {"message_type": "user_text"},
        )
        assert result.intent.value == "chat", f"期望 chat，实际: {result.intent.value}"
        print(f"\n[规则-任务] intent={result.intent.value}, confidence={result.confidence}")

    @pytest.mark.asyncio
    async def test_intervention_intent(self, config: ConfigManager):
        """干预关键词 → INTERVENTION 意图。"""
        from crescent.models.intent import RunningTaskSummary
        from crescent.routing.intent_resolver import IntentResolver

        resolver = IntentResolver(config=config.get_intent_config())
        running = [RunningTaskSummary(
            task_id="task_001", description="写一篇文章",
            current_loop=3, started_at="2024-01-01T00:00:00",
        )]
        result = await resolver.resolve("停一下那个任务", running, {"message_type": "user_text"})
        assert result.intent.value == "intervention", f"期望 intervention，实际: {result.intent.value}"
        print(f"\n[规则-干预] intent={result.intent.value}, confidence={result.confidence}")


# ── 测试 7: IntentResolver LLM 分类 ─────────────────────────────


class TestIntentResolverLLM:
    """验证 IntentResolver 的 LLM 回退分类。"""

    @pytest.mark.asyncio
    async def test_ambiguous_input(self, config: ConfigManager):
        """模糊输入触发 LLM 分类。"""
        _skip_if_no_api(config)
        from crescent.routing.intent_resolver import IntentResolver

        engine = await _create_engine(config)
        try:
            resolver = IntentResolver(llm_engine=engine, config=config.get_intent_config())
            result = await resolver.resolve(
                "嗯，我想知道能不能帮我处理一下那个数据的问题",
                [], {"message_type": "user_text"},
            )
            assert result.intent.value in ("chat", "new_task"), f"未知意图: {result.intent.value}"
            print(f"\n[LLM分类] intent={result.intent.value}, confidence={result.confidence}")
        finally:
            await _close_engine(engine)


# ── 测试 8: SessionManager 端到端 ────────────────────────────────


class TestSessionManagerE2E:
    """验证 SessionManager 端到端消息处理流程。"""

    @pytest.mark.asyncio
    async def test_chat_flow(self, config: ConfigManager, storage_manager):
        """完整对话流程: ChannelMessage → ProcessResult。"""
        _skip_if_no_api(config)

        engine = await _create_engine(config)
        try:
            event_bus = EventBus()
            session_mgr, _, _ = _build_components(config, engine, storage_manager, event_bus)

            message = ChannelMessage(
                channel_type="web", user_id="e2e_test_user",
                session_id="", content="你好啊", workspace_id="general",
            )
            t0 = time.monotonic()
            result = await session_mgr.process_input(message)
            elapsed = time.monotonic() - t0

            assert result is not None, "SessionManager 返回 None"
            assert result.type in ("chat_response", "confirm_intent", "task_submitted"), f"意外类型: {result.type}"
            assert result.content and len(result.content) > 0, "响应内容为空"
            assert message.session_id, "session_id 未被自动赋值"
            print(f"\n[E2E 对话] ({elapsed:.2f}s)")
            print(f"  session_id: {message.session_id}")
            print(f"  type: {result.type}")
            print(f"  content: {result.content[:200]}")

            # 验证消息持久化
            messages = await storage_manager.get_recent_messages(message.session_id, 5)
            assert len(messages) >= 2, f"期望至少 2 条消息，实际: {len(messages)}"
            print(f"  持久化消息数: {len(messages)}")
        finally:
            await _close_engine(engine)

    @pytest.mark.asyncio
    async def test_session_reuse(self, config: ConfigManager, storage_manager):
        """会话复用: 同一用户多次输入应复用会话。"""
        _skip_if_no_api(config)

        engine = await _create_engine(config)
        try:
            event_bus = EventBus()
            session_mgr, _, _ = _build_components(config, engine, storage_manager, event_bus)
            user_id = "e2e_reuse_user"

            msg1 = ChannelMessage(
                channel_type="web", user_id=user_id, session_id="",
                content="你好", workspace_id="general",
            )
            r1 = await session_mgr.process_input(msg1)
            session_id_1 = msg1.session_id
            assert session_id_1, "第一条消息未分配 session_id"
            print(f"\n[会话复用] 第1条 session_id: {session_id_1}")

            msg2 = ChannelMessage(
                channel_type="web", user_id=user_id, session_id="",
                content="还记得我刚才说了什么吗？", workspace_id="general",
            )
            r2 = await session_mgr.process_input(msg2)
            session_id_2 = msg2.session_id
            print(f"[会话复用] 第2条 session_id: {session_id_2}")

            assert session_id_1 == session_id_2, f"会话未复用: {session_id_1} != {session_id_2}"
            assert r2.content and len(r2.content) > 0
        finally:
            await _close_engine(engine)


# ── 测试 9: 配置验证 ─────────────────────────────────────────────


class TestConfigValidation:
    """验证配置文件完整性。"""

    def test_llm_config(self, config: ConfigManager):
        """LLM 配置完整性。"""
        llm_cfg = config.get_llm_config()
        provider = llm_cfg.get("provider")
        model = llm_cfg.get("model")
        api_key = llm_cfg.get("api_key")
        base_url = llm_cfg.get("base_url")

        assert provider, "缺少 llm.provider"
        assert model, "缺少 llm.model"
        assert api_key and len(api_key) > 8, "llm.api_key 未配置或过短"
        # base_url 可为空（provider 使用其 SDK 默认端点）
        assert llm_cfg.get("capability") == "chat", "主对话模型 capability 应为 chat"
        print(f"\n[配置] provider={provider}, model={model}, base_url={base_url}")
        print(f"  api_key={api_key[:4]}****, temperature={llm_cfg.get('temperature')}")
        print(f"  max_tokens={llm_cfg.get('max_tokens')}, timeout={llm_cfg.get('timeout_seconds')}")

    def test_intent_config(self, config: ConfigManager):
        """意图解析配置完整性。"""
        intent_cfg = config.get_intent_config()
        assert "intervention_keywords" in intent_cfg
        assert len(intent_cfg["intervention_keywords"]) > 0
        print(f"\n[意图配置] intervention_keywords={len(intent_cfg['intervention_keywords'])}个")
