"""Integration tests for all stub implementations."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from crescent.capability.context.memory_store import MemoryStore
from crescent.capability.context.base import (
    _PREVIEW_ELLIPSIS,
    FOLD_RECORD_MARKER,
    BaseContextStrategy,
    ContextOverflowError,
    StrategyMeta,
)
from crescent.capability.memory.maintainer import MemoryMaintainer
from crescent.capability.tool.base import BaseTool, ToolContext
from crescent.capability.tool.tool_registry import ToolRegistry
from crescent.capability.tool.tool_filter import ToolFilter
from crescent.capability.tool.tool_manager import ToolManager
from crescent.capability.skill.skill_index import SkillIndex
from crescent.capability.skill.skill_matcher import SkillMatcher
from crescent.capability.extension.listener_manager import ListenerManager
from crescent.core.event_bus import EventBus
from crescent.models.memory import MemoryEntry
from crescent.models.tool import ToolMeta, ToolCallResult
from crescent.models.skill import SkillMeta
from crescent.models.context import AssembledContext, ChatMessage, CompressionConfig


class _StubTool(BaseTool):
    def __init__(self, name, description="", category="general", keywords=None,
                 is_core=False, param_schema=None):
        self._meta = ToolMeta(
            name=name,
            description=description,
            category=category,
            keywords=keywords or [],
            param_schema=param_schema or {},
            is_core=is_core,
        )

    @property
    def meta(self) -> ToolMeta:
        return self._meta

    def execute(self, params: dict, ctx: ToolContext) -> ToolCallResult:
        return ToolCallResult(success=True, result="stub result")


class TestMemoryStore:
    def test_add_and_get(self):
        store = MemoryStore()
        store.load_index("u1", [
            {"type": "preference", "key": "lang", "value": "中文", "importance": 5, "active": True},
            {"type": "fact", "key": "name", "value": "张三", "importance": 3, "active": True},
        ])
        entries = store.get_user_memories("u1")
        assert len(entries) == 2
        assert entries[0].importance >= entries[1].importance

    def test_workspace_memories(self):
        store = MemoryStore()
        store.load_index("u1:ws1", [
            {"type": "workspace_fact", "key": "ws1", "value": "项目A", "importance": 4, "active": True},
        ])
        entries = store.get_workspace_memories("u1", "ws1")
        assert len(entries) == 1
        assert entries[0].value == "项目A"

    def test_search(self):
        store = MemoryStore()
        store.load_index("u1", [
            {"type": "preference", "key": "lang", "value": "中文回复", "importance": 5, "active": True},
            {"type": "fact", "key": "city", "value": "北京", "importance": 3, "active": True},
        ])
        results = store.search("中文", "u1")
        assert len(results) == 1
        assert results[0].key == "lang"

    def test_invalidate(self):
        store = MemoryStore()
        store.load_index("u1", [])
        assert "u1" in store._cache
        store.invalidate("u1")
        assert "u1" not in store._cache

    def test_clear(self):
        store = MemoryStore()
        store.load_index("u1", [])
        store.load_index("u2", [])
        store.clear()
        assert len(store._cache) == 0


class TestToolRegistry:
    def test_register_and_get(self):
        reg = ToolRegistry()
        tool = _StubTool(name="test_tool", description="A test tool", category="general")
        reg.register(tool)
        assert reg.get("test_tool") is not None
        assert reg.get("test_tool").name == "test_tool"

    def test_unregister(self):
        reg = ToolRegistry()
        reg.register(_StubTool(name="t1"))
        reg.unregister("t1")
        assert reg.get("t1") is None

    def test_get_by_category(self):
        reg = ToolRegistry()
        reg.register(_StubTool(name="t1", category="file"))
        reg.register(_StubTool(name="t2", category="web"))
        reg.register(_StubTool(name="t3", category="file"))
        results = reg.get_by_category("file")
        assert len(results) == 2

    def test_get_all(self):
        reg = ToolRegistry()
        reg.register(_StubTool(name="t1"))
        reg.register(_StubTool(name="t2"))
        assert len(reg.get_all()) == 2


class TestToolFilter:
    def test_filter_core_tools(self):
        reg = ToolRegistry()
        reg.register(_StubTool(name="core1", is_core=True))
        reg.register(_StubTool(name="optional1", is_core=False, keywords=["search"]))
        filt = ToolFilter(reg)
        result = filt.filter(None, "some intent")
        assert any(t.name == "core1" for t in result)

    def test_filter_with_skill(self):
        reg = ToolRegistry()
        reg.register(_StubTool(name="core1", is_core=True))
        reg.register(_StubTool(name="file_read", is_core=False))
        skill = SkillMeta(name="coder", required_tools=["file_read"])
        filt = ToolFilter(reg)
        result = filt.filter(skill, "coding task")
        names = [t.name for t in result]
        assert "core1" in names
        assert "file_read" in names


class TestToolManager:
    def test_register_builtin_tools(self):
        reg = ToolRegistry()
        filt = ToolFilter(reg)
        bus = EventBus()
        mgr = ToolManager(reg, filt, bus)
        mgr.register_builtin_tools()
        assert reg.get("file_read") is not None
        assert reg.get("file_write") is not None
        assert reg.get("command_executor") is not None
        assert reg.get("customer_input") is not None

    def test_get_schemas(self):
        reg = ToolRegistry()
        reg.register(_StubTool(name="t1", description="Test", param_schema={"type": "object"}))
        filt = ToolFilter(reg)
        bus = EventBus()
        mgr = ToolManager(reg, filt, bus)
        schemas = mgr.get_schemas(["t1"])
        assert len(schemas) == 1
        assert schemas[0]["type"] == "function"
        assert schemas[0]["function"]["name"] == "t1"


class TestSkillIndex:
    def test_build_and_search(self):
        idx = SkillIndex()
        skills = [
            SkillMeta(name="coder", tags=["code", "python"], applicable_tasks=["coding"]),
            SkillMeta(name="writer", tags=["write", "article"], applicable_tasks=["writing"]),
        ]
        idx.build(skills)
        results = idx.search_by_tag(["code"])
        assert len(results) >= 1
        assert results[0].name == "coder"

    def test_add_and_remove(self):
        idx = SkillIndex()
        skill = SkillMeta(name="test", tags=["t1"])
        idx.add(skill)
        assert idx.get("test") is not None
        idx.remove("test")
        assert idx.get("test") is None


class TestSkillMatcher:
    def test_exact_match(self):
        idx = SkillIndex()
        idx.build([SkillMeta(name="coder", applicable_tasks=["coding task"])])
        matcher = SkillMatcher(idx)
        skill, conf = matcher.find("please do a coding task")
        assert skill is not None
        assert conf == 1.0

    def test_no_match(self):
        idx = SkillIndex()
        idx.build([SkillMeta(name="coder", tags=["code"], applicable_tasks=["coding"])])
        matcher = SkillMatcher(idx)
        skill, conf = matcher.find("play music")
        assert skill is None or conf == 0.0


class TestListenerManager:
    def test_register_and_list(self):
        mgr = ListenerManager()

        class DummyListener:
            name = "dummy"
            listener_type = "channel"
            _running = False
            def is_running(self): return self._running

        l = DummyListener()
        # Can't register non-BaseListener directly since register expects BaseListener
        # But the dict assignment works
        mgr._listeners["dummy"] = l
        assert mgr.get_listener("dummy") is not None
        listeners = mgr.list_listeners()
        assert len(listeners) == 1

    def test_get_channel_listeners(self):
        mgr = ListenerManager()

        class ChannelListener:
            name = "ch1"
            listener_type = "channel"
            _running = False
            def is_running(self): return self._running

        class OtherListener:
            name = "ev1"
            listener_type = "other"
            _running = False
            def is_running(self): return self._running

        mgr._listeners["ch1"] = ChannelListener()
        mgr._listeners["ev1"] = OtherListener()
        channels = mgr.get_channel_listeners()
        assert len(channels) == 1
        assert channels[0].name == "ch1"


class _StubContextStrategy(BaseContextStrategy):
    """最小具体策略：只需 build_context，用于验证父类保命阶梯。"""

    def __init__(self, config=None, shrink_count: int = 0):
        super().__init__(config)
        self._shrink_count = shrink_count
        self.shrink_calls = 0

    @property
    def meta(self) -> StrategyMeta:
        return StrategyMeta(mode="stub")

    async def build_context(self, task, interventions=None):
        raise NotImplementedError("本测试只走 check_and_compress")

    async def shrink_records(self, context, task=None):
        self.shrink_calls += 1
        return self._shrink_count


def _tool_ctx(estimate: int = 5000, content_chars: int = 4000) -> AssembledContext:
    return AssembledContext(
        messages=[
            ChatMessage(role="system", content="Hi"),
            ChatMessage(role="user", content="[工具结果 Loop 1]"),
            ChatMessage(role="tool", content="x" * content_chars),
        ],
        token_estimate=estimate,
    )


def _record(index: int, chars: int = 4) -> ChatMessage:
    """一条折叠记录消息（``chars`` 控制体量，用于构造超窗场景）。"""
    return ChatMessage(
        role="user",
        content=f"{FOLD_RECORD_MARKER}{index}｜覆盖 t{index}#1 → t{index}#2】\n"
        + "旧" * chars,
    )


def _record_ctx(sizes: tuple[int, ...] = (800, 4), estimate: int = 5000) -> AssembledContext:
    return AssembledContext(
        messages=[ChatMessage(role="system", content="Hi")]
        + [_record(i + 1, size) for i, size in enumerate(sizes)],
        token_estimate=estimate,
    )


class TestBaseContextStrategy:
    @pytest.mark.asyncio
    async def test_no_compress_under_budget(self):
        class MockLLM:
            async def chat(self, *a, **kw): return ""

        comp = _StubContextStrategy(CompressionConfig(token_budget=8000))
        ctx = AssembledContext(
            messages=[ChatMessage(role="system", content="Hi")],
            token_estimate=100,
        )
        result = await comp.check_and_compress(ctx)
        assert not result.compressed
        assert len(result.compress_stages) == 0

    @pytest.mark.asyncio
    async def test_s1_truncates_tool_payloads(self):
        """S1：工具结果按 tool_preview_chars 前后各半截断，中段丢弃。"""
        comp = _StubContextStrategy(
            CompressionConfig(token_budget=100, tool_preview_chars=200)
        )
        result = await comp.check_and_compress(_tool_ctx())

        assert result.compressed
        assert result.compress_stages == ["s1_tool_preview"]
        tool_msg = result.messages[2]
        assert len(tool_msg.content) == 200 + len(_PREVIEW_ELLIPSIS)
        assert tool_msg.content.startswith("x" * 100)
        assert tool_msg.content.endswith("x" * 100)
        assert "中间省略" in tool_msg.content
        # 估算按截断后内容重算，已低于阈值
        assert result.token_estimate <= 85

    @pytest.mark.asyncio
    async def test_s1_clips_tool_call_arguments(self):
        """S1：native 结构化 tool_calls 的 arguments 同样前后截断。"""
        comp = _StubContextStrategy(
            CompressionConfig(token_budget=100, tool_preview_chars=200)
        )
        ctx = AssembledContext(
            messages=[
                ChatMessage(role="system", content="Hi"),
                ChatMessage(
                    role="assistant",
                    content="调用中",
                    tool_calls=[
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "file_read", "arguments": "y" * 4000},
                        }
                    ],
                ),
            ],
            token_estimate=5000,
        )
        result = await comp.check_and_compress(ctx)
        args = result.messages[1].tool_calls[0]["function"]["arguments"]
        assert len(args) == 200 + len(_PREVIEW_ELLIPSIS)

    @pytest.mark.asyncio
    async def test_s2_drops_oldest_fold_record(self):
        """S2：S1 不够时整条淘汰最老折叠记录，并从消息列表摘除。"""
        comp = _StubContextStrategy(CompressionConfig(token_budget=100), shrink_count=1)
        result = await comp.check_and_compress(_record_ctx())

        assert result.compress_stages == ["s1_tool_preview", "s2_drop_records"]
        assert comp.shrink_calls == 1
        contents = [m.text_content for m in result.messages]
        assert not any(f"{FOLD_RECORD_MARKER}1" in c for c in contents)
        assert any(f"{FOLD_RECORD_MARKER}2" in c for c in contents)
        assert result.token_estimate <= 85

    @pytest.mark.asyncio
    async def test_s2_repeats_until_under_threshold(self):
        """多条记录超窗时逐条淘汰，直到降到阈值以下。"""
        comp = _StubContextStrategy(CompressionConfig(token_budget=100), shrink_count=1)
        result = await comp.check_and_compress(_record_ctx(sizes=(800, 800, 4)))

        assert comp.shrink_calls == 2
        assert result.compress_stages == [
            "s1_tool_preview",
            "s2_drop_records",
            "s2_drop_records",
        ]
        assert f"{FOLD_RECORD_MARKER}3" in result.messages[1].text_content

    @pytest.mark.asyncio
    async def test_overflow_raises_when_ladder_exhausted(self):
        """阶梯走完仍超窗 → 抛 ContextOverflowError（终结任务）。"""
        comp = _StubContextStrategy(CompressionConfig(token_budget=100))
        with pytest.raises(ContextOverflowError) as excinfo:
            await comp.check_and_compress(_record_ctx(sizes=(800,)))

        assert "压缩阶梯已走完仍超窗" in str(excinfo.value)
