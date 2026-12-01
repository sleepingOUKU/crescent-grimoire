"""长任务执行验证测试 — TaskAgent AgentLoop、LLM 交互、上下文压缩、干预系统。

覆盖 VERIFICATION_GUIDE.md 第二部分 §6-§9:
  §6: TaskAgent 多轮执行验证 (TC-TA-001 ~ TC-TA-008)
  §7: 长任务压力验证 (TC-LT-001 ~ TC-LT-006)
  §8: 任务队列验证 (TC-TQ-001 ~ TC-TQ-007)
  §9: 干预系统验证 (TC-IS-001 ~ TC-IS-003)

运行方式:
    python -m pytest tests/test_long_task_execution.py -v
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from crescent.capability.extension.base_plugin import HookContext
from crescent.core.event_bus import EventType
from crescent.execution.intervention_queue import InterventionQueue
from crescent.execution.task_agent import TaskAgent
from crescent.execution.task_queue import QueueEntry, TaskQueue
from crescent.execution.task_registry import RunningTaskInfo, TaskRegistry
from crescent.models.context import AssembledContext, ChatMessage
from crescent.models.task import AgentLoop, Task, TaskStatus
from crescent.models.tool import ToolCallResult
from crescent.models.process import ProcessResult


async def run_stream_to_result(agent: TaskAgent, task: Task) -> ProcessResult:
    """将 execute_stream 的异步生成器结果转换为 ProcessResult。"""
    result = ProcessResult(type="task_result", content="", task_id=task.task_id)
    async for evt in agent.execute_stream(task):
        evt_type = evt.get("type")
        if evt_type == "done":
            result = ProcessResult(
                type="task_result",
                content=evt.get("content", ""),
                task_id=task.task_id,
            )
        elif evt_type == "cancelled":
            result = ProcessResult(
                type="task_cancelled",
                content="任务已被取消",
                task_id=task.task_id,
            )
        elif evt_type == "error":
            result = ProcessResult(
                type="task_failed",
                content=evt.get("message", "任务执行失败"),
                task_id=task.task_id,
            )
    return result


# ── Mock 组件 ─────────────────────────────────────────────────────────────


class MockLLMEngine:
    """模拟 LLMEngine，按序返回预设响应。"""

    def __init__(self, responses: list[str]) -> None:
        self._responses = responses
        self._call_index = 0

    async def chat(
        self,
        messages: list[ChatMessage],
        purpose: str = "agent_loop",
        **kw: Any,
    ) -> str | AsyncGenerator[str, None]:
        idx = min(self._call_index, len(self._responses) - 1) if self._responses else 0
        self._call_index += 1
        if not self._responses:
            raise RuntimeError("No LLM responses configured")
        
        response = self._responses[idx]
        if kw.get("stream"):
            async def gen():
                yield response
            return gen()
        return response

    def get_last_usage(self, purpose: str = "agent_loop") -> dict[str, int]:
        return {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}

    def get_tool_dialect(self, purpose: str = "agent_loop"):
        """本文件全部用哨兵文本协议喂响应 → 显式钉在 text 方言。

        native 自 2026-11-03 起是全局默认（工具走 provider 的 tools 通道），
        真实引擎按路由模型给出方言；mock 引擎必须显式声明，否则 TaskAgent
        会走 native 分支、文本哨兵不被识别。
        """
        from crescent.core.tool_dialects import DialectRegistry

        return DialectRegistry.get().get_dialect("text")


class MockContextManager:
    """模拟 ContextManager，返回固定 AssembledContext。"""

    def __init__(self) -> None:
        self.build = AsyncMock(side_effect=self._build_impl)
        self.build_count = 0
        # NOTE 池写入记录（供断言）：[(session_id, task_id, loop_index, content, replace_idx)]
        self.notes: list[dict] = []

    async def append_note(
        self,
        session_id: str,
        task_id: str,
        loop_index: int,
        content: str,
        replace_idx: int | list[int] | None = None,
    ) -> None:
        self.notes.append(
            {
                "session_id": session_id,
                "task_id": task_id,
                "loop_index": loop_index,
                "content": content,
                "replace_idx": replace_idx,
            }
        )

    async def _build_impl(self, task: Task, **kw: Any) -> AssembledContext:
        self.build_count += 1
        return AssembledContext(
            prompt="test prompt",
            messages=[
                ChatMessage(role="system", content="test system prompt"),
                ChatMessage(role="user", content=task.description),
            ],
            token_estimate=100,
        )


class MockContextStrategy:
    """模拟上下文策略的压缩环节，可配置是否触发压缩。"""

    def __init__(self, trigger_compress: bool = False) -> None:
        self._trigger = trigger_compress
        self._config = None
        self.check_and_compress = AsyncMock(side_effect=self._compress_impl)
        self.compress_count = 0

    async def _compress_impl(
        self, context: AssembledContext, task=None, allow_fold: bool = True
    ) -> AssembledContext:
        self.compress_count += 1
        if self._trigger:
            context.compressed = True
            context.compress_stages = ["rule_trim", "llm_summary"]
        return context


class MockContextPipeline:
    """模拟 ContextPipeline：assemble = build + check_and_compress。

    保持既有断言口径：``comp.context.build_count`` / ``comp.compressor.compress_count``
    仍分别统计两步调用（管线只是把两步串成一个入口）。
    """

    def __init__(self, context: MockContextManager, compressor: MockContextStrategy) -> None:
        self._context = context
        self._compressor = compressor
        self.assemble = AsyncMock(side_effect=self._assemble_impl)

    async def _assemble_impl(
        self, task: Task, interventions: list[str] | None = None
    ) -> AssembledContext:
        context = await self._context.build(task, interventions=interventions)
        return await self._compressor.check_and_compress(context, task=task)


class MockToolManager:
    """模拟 ToolManager，可注入异常。"""

    def __init__(self, raise_on_call: bool = False) -> None:
        self._raise = raise_on_call
        self.execute = AsyncMock(side_effect=self._execute_impl)

    async def _execute_impl(
        self, tool_name: str, params: dict, task_id: str, **kwargs,
    ) -> ToolCallResult:
        # kwargs 兼容 ToolManager.execute 新增的 task_metadata/session_id 参数
        if self._raise:
            raise RuntimeError(f"Tool {tool_name} execution failed")
        return ToolCallResult(
            success=True, result=f"Result of {tool_name}",
        )


class MockPluginManager:
    """模拟 PluginManager，fire() 透传返回 ctx。"""

    def __init__(self) -> None:
        self.fire = AsyncMock(side_effect=self._fire_impl)

    async def _fire_impl(
        self, hook_name: str, ctx: HookContext,
    ) -> HookContext:
        return ctx


class MockTaskRegistry:
    """模拟 TaskRegistry，内存字典记录。"""

    def __init__(self) -> None:
        self._tasks: dict[str, RunningTaskInfo] = {}

    def register(self, task_id: str, info: RunningTaskInfo) -> None:
        self._tasks[task_id] = info

    def unregister(self, task_id: str) -> None:
        self._tasks.pop(task_id, None)

    def update(
        self, task_id: str, current_loop: int, recent_actions: list[dict],
    ) -> None:
        if task_id in self._tasks:
            self._tasks[task_id].current_loop = current_loop
            self._tasks[task_id].recent_actions = recent_actions[-3:]

    def get_task(self, task_id: str) -> RunningTaskInfo | None:
        return self._tasks.get(task_id)

    def get_running_tasks(
        self, user_id: str | None = None, session_id: str | None = None,
    ) -> list[RunningTaskInfo]:
        tasks = list(self._tasks.values())
        if user_id:
            tasks = [t for t in tasks if t.user_id == user_id]
        if session_id:
            tasks = [t for t in tasks if getattr(t, "session_id", "") == session_id]
        return tasks

    def count(self, user_id: str | None = None) -> int:
        return len(self.get_running_tasks(user_id))


class MockStorageManager:
    """模拟 StorageManager，记录调用。"""

    def __init__(self) -> None:
        self.save_task = AsyncMock()
        self.append_task_event = AsyncMock()
        self.get_session = AsyncMock(
            return_value={"session_id": "session_001"},
        )
        self.append_session_message = AsyncMock()
        self.append_queue_event = AsyncMock()
        self.get_queue_events = AsyncMock(return_value=[])
        self.read_session_pinned = AsyncMock(return_value=[])


class MockEventBus:
    """模拟 EventBus，收集所有发布的事件。"""

    def __init__(self) -> None:
        self.published: list[tuple[EventType, dict]] = []
        self.publish = AsyncMock(side_effect=self._publish_impl)

    async def _publish_impl(
        self, event_type: EventType, data: dict | None = None,
    ) -> None:
        self.published.append((event_type, data or {}))


# ── Fixtures ──────────────────────────────────────────────────────────────


@dataclass
class MockComponents:
    """聚合所有 Mock 组件。"""

    llm: MockLLMEngine
    context: MockContextManager
    compressor: MockContextStrategy
    tool_manager: MockToolManager
    plugin_manager: MockPluginManager
    task_registry: MockTaskRegistry
    storage: MockStorageManager
    event_bus: MockEventBus

    @property
    def pipeline(self) -> MockContextPipeline:
        """按需构造并缓存：同一 comp 的 build/compress 计数跨调用连续。"""
        cached = getattr(self, "_pipeline", None)
        if cached is None:
            cached = MockContextPipeline(self.context, self.compressor)
            self._pipeline = cached
        return cached


@pytest.fixture
def mock_components() -> MockComponents:
    """默认 Mock 组件集合。"""
    return MockComponents(
        llm=MockLLMEngine(
            ['<thinking>done</thinking><result>任务完成</result>'],
        ),
        context=MockContextManager(),
        compressor=MockContextStrategy(),
        tool_manager=MockToolManager(),
        plugin_manager=MockPluginManager(),
        task_registry=MockTaskRegistry(),
        storage=MockStorageManager(),
        event_bus=MockEventBus(),
    )


@pytest.fixture
def make_task_agent():
    """工厂 fixture: 用 MockComponents 构造 TaskAgent。"""

    def _factory(
        mc: MockComponents | None = None,
    ) -> tuple[TaskAgent, MockComponents]:
        comp = mc or MockComponents(
            llm=MockLLMEngine(
                ['<thinking>done</thinking><result>任务完成</result>'],
            ),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent = TaskAgent(
            llm_engine=comp.llm,
            context_manager=comp.context,
            context_pipeline=comp.pipeline,
            tool_manager=comp.tool_manager,
            plugin_manager=comp.plugin_manager,
            task_registry=comp.task_registry,
            storage_manager=comp.storage,
            event_bus=comp.event_bus,
        )
        return agent, comp

    return _factory


@pytest.fixture
def sample_task() -> Task:
    """标准 Task 对象。"""
    return Task(
        task_id="task_001",
        workspace_id="ws1",
        user_id="user1",
        session_id="session_001",
        description="分析代码文件",
        agent_type="task",
    )


# ── §6: TaskAgent 多轮执行验证 ───────────────────────────────────────────


class TestTaskAgentCoreExecution:
    """TC-TA-001 ~ TC-TA-008: TaskAgent 核心执行链路。"""

    @pytest.mark.asyncio
    async def test_single_loop_completion(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-TA-001: LLM 直接返回结果，1 轮完成。"""
        agent, comp = make_task_agent()
        result = await run_stream_to_result(agent, sample_task)

        assert result.type == "task_result"
        assert result.content == "任务完成"
        assert sample_task.status == TaskStatus.COMPLETED
        assert len(sample_task.agent_loops) == 1
        assert sample_task.agent_loops[0].execute == {}
        assert sample_task.completed_at is not None
        # 注册表已注销
        assert comp.task_registry.get_task("task_001") is None

    @pytest.mark.asyncio
    async def test_multi_tool_calls(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-TA-002: 3 轮工具调用后完成。"""
        responses = [
            '<thinking>需要读文件</thinking><tool_call><name>file_read</name><params>{"path": "/test"}</params></tool_call>',
            '<thinking>需要分析</thinking><tool_call><name>code_analyze</name><params>{"code": "..."}</params></tool_call>',
            '<thinking>完成</thinking><result>分析结果如下...</result>',
        ]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)
        result = await run_stream_to_result(agent, sample_task)

        assert len(sample_task.agent_loops) == 3
        assert (
            sample_task.agent_loops[0].execute["tool_name"]
            == "file_read"
        )
        assert sample_task.agent_loops[0].execute["success"] is True
        assert (
            sample_task.agent_loops[1].execute["tool_name"]
            == "code_analyze"
        )
        # 最后一轮无工具调用
        assert sample_task.agent_loops[2].execute == {}
        assert sample_task.result == "分析结果如下..."
        assert sample_task.total_tokens == 90  # 3 × 30
        assert result.type == "task_result"

    @pytest.mark.asyncio
    async def test_max_loop_limit(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-TA-003: 达到 30 轮上限后强制停止。"""
        responses = [f'<thinking>继续</thinking><tool_call><name>noop{i}</name><params>{{"i": {i}}}</params></tool_call>' for i in range(35)]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, _ = make_task_agent(mc)
        await run_stream_to_result(agent, sample_task)

        assert len(sample_task.agent_loops) == 30
        assert sample_task.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_tool_execution_failure(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-TA-004: 工具抛异常导致任务整体失败。"""
        responses = [
            '<thinking>尝试</thinking><tool_call><name>bad_tool</name><params>{}</params></tool_call>',
        ]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(raise_on_call=True),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)
        result = await run_stream_to_result(agent, sample_task)

        assert sample_task.status == TaskStatus.FAILED
        assert "bad_tool" in sample_task.error
        assert result.type == "task_failed"
        # 注册表已清理
        assert comp.task_registry.get_task("task_001") is None

    def test_parse_llm_response_strategies(
        self, make_task_agent,
    ) -> None:
        """TC-TA-005: 6 种 LLM 响应解析策略。"""
        agent, _ = make_task_agent()

        # (a) Markdown 代码块包裹的 XML（thinking 标签已废弃，不再解析）
        resp_a = '```xml\n<thinking>分析</thinking><result>结果</result>\n```'
        parsed = agent._parse_llm_response(resp_a)
        assert parsed["thinking"] == ""
        assert parsed["result"] == "结果"

        # (b) XML 前后有说明文字
        resp_b = (
            '好的，以下是结果:\n'
            '<thinking>思考</thinking><result>答案</result>\n'
            '希望有帮助'
        )
        parsed = agent._parse_llm_response(resp_b)
        assert parsed["result"] == "答案"

        # (c) reasoning_content 含 literal newlines（thinking 由 reasoning 承载）
        parsed = agent._parse_llm_response(
            "<result>ok</result>", native_reasoning="line1\nline2"
        )
        assert "line1" in parsed.get("thinking", "")
        assert parsed["result"] == "ok"

        # (d) 纯文本（非 XML）
        parsed = agent._parse_llm_response("这是纯文本回复")
        assert parsed["result"] == "这是纯文本回复"
        assert parsed["thinking"] == ""

        # (e) 空响应
        parsed = agent._parse_llm_response("")
        assert parsed["thinking"] == ""
        assert parsed["result"] == ""

        # (f) result 闭标签缺失（LLM 省略/流式截断）：后备正则提取内容，标签不泄漏
        resp_f = '<result>您好！请问您想查询哪个城市的天气？\n比如「北京」「上海」'
        parsed = agent._parse_llm_response(resp_f)
        assert "<result>" not in parsed["result"]
        assert parsed["result"].startswith("您好")

    @pytest.mark.asyncio
    async def test_task_execution_exception(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-TA-006: LLM 抛异常，任务标记为 FAILED。"""
        mc = MockComponents(
            llm=MockLLMEngine([]),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        mc.llm.chat = AsyncMock(
            side_effect=Exception("LLM service unavailable"),
        )
        agent, comp = make_task_agent(mc)
        result = await run_stream_to_result(agent, sample_task)

        assert result.type == "task_failed"
        assert sample_task.status == TaskStatus.FAILED
        assert "LLM service unavailable" in sample_task.error
        # TASK_FAILED 事件已发布
        event_types = [e[0] for e in comp.event_bus.published]
        assert EventType.TASK_FAILED in event_types
        # 注册表已清理（finally 块）
        assert comp.task_registry.get_task("task_001") is None
        # save_task 被调用（保存失败状态）
        comp.storage.save_task.assert_called()

    @pytest.mark.asyncio
    async def test_task_result_writeback(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-TA-007: 任务结果回写会话。"""
        agent, comp = make_task_agent()
        await run_stream_to_result(agent, sample_task)

        comp.storage.append_session_message.assert_called_once()
        call_args = comp.storage.append_session_message.call_args
        session_id_arg = call_args[0][0]
        message_arg = call_args[0][1]
        assert session_id_arg == "session_001"
        assert message_arg["role"] == "assistant"
        assert message_arg["type"] == "task_result"
        assert message_arg["task_id"] == "task_001"
        # 结构化字段单一数据源：不再写入 content，description/result 独立存储
        assert "content" not in message_arg
        assert message_arg["description"] == sample_task.description
        assert message_arg["result"]

    @pytest.mark.asyncio
    async def test_event_publish_completeness(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-TA-008: 事件发布完整性与顺序。"""
        responses = [
            '<thinking>t1</thinking><tool_call><name>tool_a</name><params>{}</params></tool_call>',
            '<thinking>done</thinking><result>完成</result>',
        ]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)
        await run_stream_to_result(agent, sample_task)

        event_types = [e[0] for e in comp.event_bus.published]
        # 验证事件顺序
        assert EventType.TASK_STARTED in event_types
        assert EventType.AGENT_TASK_START in event_types
        assert event_types.count(EventType.AGENT_LOOP_END) == 2
        assert EventType.TASK_COMPLETED in event_types
        assert EventType.AGENT_TASK_END in event_types

        # 验证顺序: STARTED → TASK_START → PROGRESS → LOOP_END × 2 → COMPLETED → TASK_END
        expected = [
            EventType.TASK_STARTED,
            EventType.AGENT_TASK_START,
            EventType.TASK_PROGRESS,
            EventType.AGENT_LOOP_END,
            EventType.TASK_PROGRESS,
            EventType.AGENT_LOOP_END,
            EventType.TASK_COMPLETED,
            EventType.AGENT_TASK_END,
        ]
        assert event_types == expected

        # 验证 TASK_COMPLETED 数据
        completed_data = [
            d for t, d in comp.event_bus.published
            if t == EventType.TASK_COMPLETED
        ][0]
        assert completed_data["iterations"] == 2
        assert completed_data["total_tokens"] == 60
        assert completed_data["result"] == "完成"


# ── §7: 长任务压力验证 ───────────────────────────────────────────────────


class TestLongTaskStress:
    """TC-LT-001 ~ TC-LT-006: 长时间运行任务稳定性。"""

    @pytest.mark.asyncio
    async def test_20_consecutive_tool_calls(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-LT-001: 20 轮连续工具调用 + 第 21 轮最终结果。"""
        tool_resps = [f'<thinking>继续</thinking><tool_call><name>step{i}</name><params>{{"i": {i}}}</params></tool_call>' for i in range(20)]
        final_resp = '<thinking>完成</thinking><result>20步分析完成</result>'
        responses = tool_resps + [final_resp]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)
        result = await run_stream_to_result(agent, sample_task)

        assert len(sample_task.agent_loops) == 21
        assert sample_task.status == TaskStatus.COMPLETED
        assert sample_task.result == "20步分析完成"
        assert sample_task.total_tokens == 21 * 30
        assert result.type == "task_result"
        # 每轮 save_task + 最终 save_task
        assert comp.storage.save_task.call_count == 22
        assert comp.storage.append_task_event.call_count == 21

    @pytest.mark.asyncio
    async def test_long_task_with_compression(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-LT-002: 长任务 + 上下文压缩触发。"""
        tool_resps = [f'<thinking>继续</thinking><tool_call><name>step</name><params>{{"i": {i}}}</params></tool_call>' for i in range(5)]
        final_resp = '<thinking>完成</thinking><result>完成</result>'
        responses = tool_resps + [final_resp]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(trigger_compress=True),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)
        await run_stream_to_result(agent, sample_task)

        # compressor 被每轮调用（6 轮）
        assert comp.compressor.compress_count == 6
        assert sample_task.status == TaskStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_long_task_with_intervention(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-LT-003: 长任务 + 中途单条干预。"""
        tool_resps = [f'<thinking>继续</thinking><tool_call><name>step</name><params>{{"i": {i}}}</params></tool_call>' for i in range(4)]
        final_resp = '<thinking>完成</thinking><result>完成</result>'
        responses = tool_resps + [final_resp]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)

        # 通过 side_effect 在第 5 次 chat 调用前注入干预
        original_chat = agent._llm.chat

        async def chat_with_intervention(*args, **kw):
            if agent._llm._call_index == 4:
                agent._intervention_queue.push("换一种更简洁的方式")
            return await original_chat(*args, **kw)

        agent._llm.chat = AsyncMock(side_effect=chat_with_intervention)
        agent._llm._call_index = 0

        result = await run_stream_to_result(agent, sample_task)

        assert sample_task.status == TaskStatus.COMPLETED
        assert len(sample_task.agent_loops) == 5
        assert result.type == "task_result"

    @pytest.mark.asyncio
    async def test_long_task_with_multiple_interventions(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-LT-004: 长任务 + 多条干预一次性消费。"""
        tool_resps = [f'<thinking>继续</thinking><tool_call><name>step</name><params>{{"i": {i}}}</params></tool_call>' for i in range(3)]
        final_resp = '<thinking>完成</thinking><result>完成</result>'
        responses = tool_resps + [final_resp]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)

        # 在第 2 轮前注入 3 条干预
        original_chat = agent._llm.chat

        async def inject_interventions(*args, **kw):
            if agent._llm._call_index == 1:
                agent._intervention_queue.push("干预1: 加速")
                agent._intervention_queue.push("干预2: 简化")
                agent._intervention_queue.push("干预3: 跳过测试")
            return await original_chat(*args, **kw)

        agent._llm.chat = AsyncMock(side_effect=inject_interventions)
        agent._llm._call_index = 0

        result = await run_stream_to_result(agent, sample_task)

        assert sample_task.status == TaskStatus.COMPLETED
        assert len(sample_task.agent_loops) == 4
        assert result.type == "task_result"

    def test_timeout_protection(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-LT-005: _should_continue 边界判定。"""
        agent, _ = make_task_agent()

        # (a) loop_index >= 29 保护
        loop_29 = AgentLoop(
            loop_index=29,
            execute={"tool_name": "x"},
        )
        assert agent._should_continue(sample_task, loop_29) is False

        # (b) 无工具调用时停止
        loop_no_tool = AgentLoop(loop_index=5, execute={})
        assert agent._should_continue(sample_task, loop_no_tool) is False

        # (c) 正常继续
        loop_ok = AgentLoop(
            loop_index=5,
            execute={"tool_name": "x"},
        )
        assert agent._should_continue(sample_task, loop_ok) is True

        # (d) loop_index=28 仍可继续
        loop_28 = AgentLoop(
            loop_index=28,
            execute={"tool_name": "x"},
        )
        assert agent._should_continue(sample_task, loop_28) is True

    @pytest.mark.asyncio
    async def test_storage_persistence(
        self, make_task_agent, sample_task,
    ) -> None:
        """TC-LT-006: 10 轮任务存储持久化验证。"""
        tool_resps = [f'<thinking>继续</thinking><tool_call><name>step</name><params>{{"i": {i}}}</params></tool_call>' for i in range(9)]
        final_resp = '<thinking>完成</thinking><result>最终结果</result>'
        responses = tool_resps + [final_resp]
        mc = MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )
        agent, comp = make_task_agent(mc)
        await run_stream_to_result(agent, sample_task)

        # 10 轮各 1 次 + 最终 1 次 = 11 次 save_task
        assert comp.storage.save_task.call_count == 11
        # 10 轮各 1 次 append_task_event
        assert comp.storage.append_task_event.call_count == 10

        # 验证事件数据结构
        for i, call in enumerate(
            comp.storage.append_task_event.call_args_list,
        ):
            event = call[0][1]
            assert "ts" in event
            assert event["loop_index"] == i
            assert "thinking" in event
            assert "token_usage" in event
            if i < 9:  # 工具调用轮
                assert event["tool_name"] == "step"
                assert "tool_params" in event
                assert "tool_result" in event
                assert "tool_success" in event
            else:  # 最终轮（无工具）
                assert event["phase"] == "llm_response"


# ── §7.5: 循环守卫端到端验证 ───────────────────────────────────────────────


class TestLoopGuardEndToEnd:
    """循环守卫 v2 升级路径端到端：软警告 → 强停 →（违抗）硬取消。

    响应用 text 方言哨兵（[[TOOL]] / [[ANSWER]]）；MockToolManager 对同名
    工具返回固定结果 → 重复调用必然「同签名同结果」，正好构造零增益场景。
    """

    @staticmethod
    def _mc(responses: list[str]) -> MockComponents:
        return MockComponents(
            llm=MockLLMEngine(responses),
            context=MockContextManager(),
            compressor=MockContextStrategy(),
            tool_manager=MockToolManager(),
            plugin_manager=MockPluginManager(),
            task_registry=MockTaskRegistry(),
            storage=MockStorageManager(),
            event_bus=MockEventBus(),
        )

    @staticmethod
    def _repeat_call() -> str:
        return (
            "[[THINK]]继续读取[[/THINK]]\n"
            "[[TOOL file_read]]\n"
            '{"path": "/repo/a.py"}\n'
            "[[/TOOL]]\n"
        )

    @pytest.mark.asyncio
    async def test_repeat_call_obey_force_stop(
        self, make_task_agent, sample_task,
    ) -> None:
        """模型重复同一调用（同参数同结果）→ 警告 → 强停 → 服从后正常收尾。"""
        responses = [self._repeat_call()] * 4 + [
            "[[THINK]]完成[[/THINK]]\n[[ANSWER]]基于已有信息完成[[/ANSWER]]"
        ]
        agent, _ = make_task_agent(self._mc(responses))
        result = await run_stream_to_result(agent, sample_task)

        # 轮次演进：增益 → 零增益(1) → 零增益(2)软警告 → 零增益(3)强停 → 最终回复
        assert len(sample_task.agent_loops) == 5
        assert sample_task.agent_loops[2].stuck_warning != ""
        assert not sample_task.agent_loops[2].force_stop
        assert sample_task.agent_loops[3].force_stop
        assert sample_task.agent_loops[3].force_stop_reason == "zero_gain"
        assert sample_task.status == TaskStatus.COMPLETED
        assert result.type == "task_result"
        assert sample_task.result == "基于已有信息完成"

    @pytest.mark.asyncio
    async def test_repeat_call_defy_force_stop_cancelled(
        self, make_task_agent, sample_task,
    ) -> None:
        """强停提示后模型仍调用工具 → 违抗路径硬取消（force_stop 干预通道）。"""
        # 只给重复响应：MockLLMEngine 越界后重复最后一条 → 永远继续调工具
        responses = [self._repeat_call()] * 8
        agent, _ = make_task_agent(self._mc(responses))
        result = await run_stream_to_result(agent, sample_task)

        # 轮次：0 增益 → 1 → 2 警告 → 3 强停 → 4 违抗（仍调用）→ 5 硬取消
        assert len(sample_task.agent_loops) == 5
        assert sample_task.agent_loops[3].force_stop
        assert sample_task.status == TaskStatus.CANCELLED
        assert result.type == "task_cancelled"


# ── §8: 任务队列验证 ─────────────────────────────────────────────────────


class TestTaskQueueLongTask:
    """TC-TQ-001 ~ TC-TQ-007: TaskQueue 并发控制与排队。"""

    @pytest.mark.asyncio
    async def test_direct_execution(self) -> None:
        """TC-TQ-001: 未达并发上限，直接执行。"""
        storage = MockStorageManager()
        event_bus = MockEventBus()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=3,
        )
        executed: list[str] = []

        async def mock_executor(entry: QueueEntry) -> None:
            executed.append(entry.task_id)

        queue.set_executor(mock_executor)

        entry = QueueEntry(
            task_id="t1", user_id="u1",
            session_id="s1", description="test",
        )
        result = await queue.submit(entry)
        await asyncio.sleep(0.05)

        assert result["status"] == "running"
        assert "t1" in executed

    @pytest.mark.asyncio
    async def test_full_load_queueing(self) -> None:
        """TC-TQ-002: 满负荷排队，前3运行后2排队。"""
        storage = MockStorageManager()
        event_bus = MockEventBus()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=3,
        )
        barrier = asyncio.Event()

        async def blocking_executor(entry: QueueEntry) -> None:
            await barrier.wait()

        queue.set_executor(blocking_executor)

        results = []
        # 5 个任务分属不同会话：全局并发槽位限制生效（会话门闩只约束同会话串行，
        # 若挤在同一会话会全部排队且第 5 个触发队列深度拒绝，无法体现满负荷排队）
        for i in range(5):
            entry = QueueEntry(
                task_id=f"t{i}", user_id="u1",
                session_id=f"s{i}", description=f"task {i}",
            )
            r = await queue.submit(entry)
            results.append(r)

        # 前 3 个 running，后 2 个 queued
        assert results[0]["status"] == "running"
        assert results[1]["status"] == "running"
        assert results[2]["status"] == "running"
        assert results[3]["status"] == "queued"
        assert results[4]["status"] == "queued"

        # 释放屏障，让所有任务完成
        barrier.set()
        await asyncio.sleep(0.1)

        status = queue.get_queue_status()
        assert status["running"] == 0

    @pytest.mark.asyncio
    async def test_priority_ordering(self) -> None:
        """TC-TQ-003: 优先级排序 HIGH → NORMAL → LOW。"""
        storage = MockStorageManager()
        event_bus = MockEventBus()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=1,
        )
        barrier = asyncio.Event()

        async def blocking_executor(entry: QueueEntry) -> None:
            await barrier.wait()

        queue.set_executor(blocking_executor)

        # 占满 1 个槽位
        entry0 = QueueEntry(
            task_id="t0", user_id="u1",
            session_id="s1", description="block",
        )
        await queue.submit(entry0)

        # 提交 3 个不同优先级（分属不同会话：_select_next 跳过会话正忙的条目，
        # 全部挤在同一会话时无法体现优先级排序）
        await queue.submit(QueueEntry(
            task_id="low", user_id="u1",
            session_id="s2", description="low", priority=2,
        ))
        await queue.submit(QueueEntry(
            task_id="high", user_id="u1",
            session_id="s3", description="high", priority=0,
        ))
        await queue.submit(QueueEntry(
            task_id="normal", user_id="u1",
            session_id="s4", description="normal", priority=1,
        ))

        # 验证 _select_next 排序
        next_entry = queue._select_next()
        assert next_entry is not None
        assert next_entry.task_id == "high"

        barrier.set()
        await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_cancel_queued_task(self) -> None:
        """TC-TQ-004: 取消排队中的任务。"""
        storage = MockStorageManager()
        event_bus = MockEventBus()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=1,
        )
        barrier = asyncio.Event()
        queue.set_executor(
            lambda e: barrier.wait(),
        )

        # 占满槽位
        await queue.submit(QueueEntry(
            task_id="t0", user_id="u1",
            session_id="s1", description="block",
        ))
        # 提交排队任务
        await queue.submit(QueueEntry(
            task_id="t1", user_id="u1",
            session_id="s1", description="queued",
        ))

        result = await queue.cancel_task("t1")
        assert result is True
        assert len(queue.get_waiting_tasks()) == 0

        barrier.set()
        await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_cancel_running_task(self) -> None:
        """TC-TQ-005: 取消运行中的任务。"""
        storage = MockStorageManager()
        event_bus = MockEventBus()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=3,
        )
        barrier = asyncio.Event()
        queue.set_executor(
            lambda e: barrier.wait(),
        )

        await queue.submit(QueueEntry(
            task_id="t0", user_id="u1",
            session_id="s1", description="running",
        ))
        await asyncio.sleep(0.05)

        result = await queue.cancel_task("t0")
        assert result is True
        assert "t0" not in queue._running

        barrier.set()
        await asyncio.sleep(0.05)

    def test_queue_status_query(self) -> None:
        """TC-TQ-006: 队列状态查询。"""
        storage = MockStorageManager()
        event_bus = MockEventBus()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=3,
        )

        status = queue.get_queue_status()
        assert "max_concurrent" in status
        assert "running" in status
        assert "waiting" in status
        assert "available" in status
        assert status["max_concurrent"] == 3
        assert status["running"] == 0
        assert status["available"] == 3

    @pytest.mark.asyncio
    async def test_queue_persistence_recovery(self) -> None:
        """TC-TQ-007: 从 journal 恢复队列状态。"""
        storage = MockStorageManager()
        # 模拟 queue.jsonl 事件序列
        storage.get_queue_events = AsyncMock(return_value=[
            {
                "event": "enqueued", "task_id": "t1",
                "user_id": "u1", "session_id": "s1",
                "description": "task1", "ts": "2024-01-01T00:00:01",
            },
            {
                "event": "enqueued", "task_id": "t2",
                "user_id": "u1", "session_id": "s1",
                "description": "task2", "ts": "2024-01-01T00:00:02",
            },
            {
                "event": "dequeued", "task_id": "t1",
                "user_id": "u1", "session_id": "s1",
                "description": "task1", "ts": "2024-01-01T00:00:03",
            },
            {
                "event": "completed", "task_id": "t1",
                "user_id": "u1", "session_id": "s1",
                "description": "task1", "ts": "2024-01-01T00:00:04",
            },
        ])
        event_bus = MockEventBus()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=3,
        )
        # 阻塞执行器：恢复的任务被自动调度后停留在 running，便于断言
        queue.set_executor(lambda entry: asyncio.Event().wait())
        await queue.initialize()

        # t1: enqueued→dequeued→completed = 不在队列
        # t2: enqueued only = 被恢复并立即调度执行（initialize 后自动出队，
        #     不再等待首个完成事件）
        assert "t2" in queue._running
        assert queue.get_waiting_tasks() == []

        # 子场景: running 状态任务恢复为 HIGH 优先级
        storage2 = MockStorageManager()
        storage2.get_queue_events = AsyncMock(return_value=[
            {
                "event": "enqueued", "task_id": "t3",
                "user_id": "u1", "session_id": "s1",
                "description": "task3", "ts": "2024-01-01T00:00:01",
            },
            {
                "event": "dequeued", "task_id": "t3",
                "user_id": "u1", "session_id": "s1",
                "description": "task3", "ts": "2024-01-01T00:00:02",
            },
            # t3 在 running 中（无 completed/failed 事件）
        ])
        queue2 = TaskQueue(
            storage_manager=storage2,
            event_bus=event_bus,
            max_concurrent=3,
        )
        queue2.set_executor(lambda entry: asyncio.Event().wait())
        await queue2.initialize()
        assert "t3" in queue2._running
        assert queue2._running["t3"].priority == 0  # HIGH priority


# ── §9: 干预系统验证 ─────────────────────────────────────────────────────


class TestInterventionSystem:
    """TC-IS-001 ~ TC-IS-003: 干预队列 + TaskRegistry 协作。"""

    def test_intervention_queue_basic_ops(self) -> None:
        """TC-IS-001: 干预队列基本操作。"""
        q = InterventionQueue()
        assert q.is_empty() is True

        q.push("指令1", "user")
        q.push("指令2", "system")
        assert q.is_empty() is False

        # peek 不弹出
        peeked = q.peek()
        assert len(peeked) == 2
        assert peeked[0].content == "指令1"
        assert peeked[1].source == "system"
        assert q.is_empty() is False  # 仍在

        # pop_all 弹出并清空
        msgs = q.pop_all()
        assert len(msgs) == 2
        assert msgs[0].content == "指令1"
        assert msgs[1].content == "指令2"
        assert q.is_empty() is True

        # 空队列 pop_all 返回空列表
        assert q.pop_all() == []

    def test_task_registry_lifecycle(self) -> None:
        """TC-IS-002: TaskRegistry 注册/注销/更新。"""
        reg = TaskRegistry()
        info = RunningTaskInfo(
            task_id="t1",
            description="test",
            user_id="u1",
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )

        # 注册
        reg.register("t1", info)
        assert reg.get_task("t1") is info
        assert reg.count() == 1

        # 更新（保留最近 3 条）
        actions = [
            {"tool": "a"}, {"tool": "b"},
            {"tool": "c"}, {"tool": "d"},
        ]
        reg.update("t1", 5, actions)
        updated = reg.get_task("t1")
        assert updated.current_loop == 5
        assert len(updated.recent_actions) == 3
        assert updated.recent_actions[-1]["tool"] == "d"

        # 用户隔离
        info2 = RunningTaskInfo(
            task_id="t2",
            description="test2",
            user_id="u2",
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )
        reg.register("t2", info2)
        assert len(reg.get_running_tasks("u1")) == 1
        assert len(reg.get_running_tasks("u2")) == 1
        assert len(reg.get_running_tasks()) == 2

        # 注销
        reg.unregister("t1")
        assert reg.get_task("t1") is None
        assert reg.count() == 1

    def test_intervention_routing(self) -> None:
        """TC-IS-003: 干预路由 — 通过 TaskRegistry 找到 InterventionQueue。"""
        reg = TaskRegistry()
        iq = InterventionQueue()
        info = RunningTaskInfo(
            task_id="t1",
            description="test",
            user_id="u1",
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=iq,
        )
        reg.register("t1", info)

        # 模拟干预路由: 通过 TaskRegistry 找到任务的 InterventionQueue
        task_info = reg.get_task("t1")
        assert task_info is not None
        assert task_info.intervention_queue is not None
        task_info.intervention_queue.push("停止执行", "user")

        # 验证干预已入队
        assert not iq.is_empty()
        msgs = iq.pop_all()
        assert msgs[0].content == "停止执行"

        # 子场景: 任务不存在
        assert reg.get_task("nonexistent") is None

        # 子场景: 多任务时需要用户选择
        iq2 = InterventionQueue()
        info2 = RunningTaskInfo(
            task_id="t2",
            description="test2",
            user_id="u1",
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=iq2,
        )
        reg.register("t2", info2)
        running = reg.get_running_tasks("u1")
        assert len(running) == 2  # 需要用户选择目标


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
