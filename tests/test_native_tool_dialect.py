"""Native ToolDialect 验证测试（设计大纲 P0–P3 验证阶段）。

覆盖：方言决议/渲染、Provider 结构化流式提取、NativeStreamAggregator 分桶、
TaskAgent native 分支端到端（结构化 tool_calls → executes 落 call id）、
delegation 标签解析与互斥、ContextManager native 回灌。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.core.llm_engine import ChatResult, StreamDelta
from crescent.core.parts import NativeStreamAggregator, SegmentIdAllocator
from crescent.core.tool_dialects import DialectRegistry, NativeDialect
from crescent.execution.task_agent import TaskAgent
from crescent.models.task import AgentLoop, Task


@pytest.fixture(autouse=True)
def _reset_registry():
    DialectRegistry.reset()
    yield
    DialectRegistry.reset()


# ═══════════════════════════════════════════════════════════════════════════════
# NativeDialect 单元
# ═══════════════════════════════════════════════════════════════════════════════


class TestNativeDialect:
    def _d(self) -> NativeDialect:
        return DialectRegistry.get().get_dialect("native")

    def test_instruction_is_shortened(self):
        d = self._d()
        for mode in ("first", "continue"):
            instr = d.render_instruction(mode)
            # 无工具格式示范块（API tools 承载）
            assert "[[TOOL" not in instr
            assert "[[/TOOL]]" not in instr
            # 保留 summary 属性规则与写操作建议约束（写类独占已降级为建议，doc 09）
            assert "pin_replace" in instr and "单独一轮" in instr

    def test_instruction_warns_note_dedup(self):
        """NOTE 规则要明确「先按主题查重再合并」，否则同一个计划会被记成多条。"""
        d = self._d()
        for mode in ("first", "continue"):
            instr = d.render_instruction(mode)
            assert "查重" in instr
            assert "一条只记一件事" in instr

    def test_render_tool_call_empty(self):
        assert self._d().render_tool_call("web_search", {"q": "x"}) == ""

    def test_parse_tool_calls_empty(self):
        d = self._d()
        assert d.parse_tool_calls("[[TOOL web_search]]\n{}\n[[/TOOL]]") == []
        assert d.parse_tool_call("anything") is None

    def test_normalize_tool_calls(self):
        d = self._d()
        calls = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "web_search", "arguments": '{"q": "北京"}'},
            },
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "file_read", "arguments": "{bad json}"},
            },
        ]
        normalized = d.normalize_tool_calls(calls)
        assert normalized[0] == {
            "tool_call_id": "call_1",
            "tool_name": "web_search",
            "tool_params": {"q": "北京"},
            "raw_arguments": '{"q": "北京"}',
        }
        # 非法 JSON：params 为空，保留 raw 供回灌 tool error
        assert normalized[1]["tool_params"] == {}
        assert normalized[1]["tool_call_id"] == "call_2"

    def test_parse_delegations(self):
        d = self._d()
        text = (
            "[[DELEGATE type=sub_agent]]\n"
            '{"agents": [{"id": "a", "goal": "g"}], "max_parallel": 2}\n'
            "[[/DELEGATE]]"
        )
        deps = d.parse_delegations(text)
        assert len(deps) == 1
        assert deps[0]["type"] == "sub_agent"
        assert deps[0]["payload"]["agents"][0]["goal"] == "g"

    def test_parse_delegations_bad_json(self):
        d = self._d()
        deps = d.parse_delegations("[[DELEGATE type=sub_agent]]\n{not json\n[[/DELEGATE]]")
        assert deps[0]["payload"] == {}

    def test_render_spawn_example_is_delegation_tag(self):
        d = self._d()
        example = d.render_spawn_example()
        assert example.startswith("[[DELEGATE type=sub_agent]]")
        assert "[[/DELEGATE]]" in example

    def test_semantic_segments_use_sentinels_same_system_as_delegation(self):
        """语义段与 delegation 同体系（哨兵）：渲染输出哨兵、解析往返一致。

        thinking 不再有 content 标签：由 reasoning_content（StreamDelta 类别）承载，
        方言层不渲染/解析它。
        """
        d = self._d()
        assert d.render_result("回复") == "[[ANSWER]]\n回复\n[[/ANSWER]]"
        summary = d.render_summary("结论", persist=True, pin_replace=2)
        assert summary == '[[NOTE persist="true" pin_replace="2"]]\n结论\n[[/NOTE]]'
        rendered = d.render_result("y") + summary
        assert "<thinking>" not in rendered and "<result>" not in rendered
        assert "<summary" not in rendered

        # 解析：哨兵主路径往返（parse_result 返回 {"text", "finish"} 两元组）
        assert d.parse_result(d.render_result("回复")) == {"text": "回复", "finish": None}
        info = d.parse_summary(summary)
        assert info == {"text": "结论", "persist": True, "pin_replace": [2]}

        # XML 输入：本方言不再解析（交给兜底链的 xml 方言）
        assert d.parse_result("<result>旧</result>") is None
        assert d.parse_summary('<summary persist="true">旧</summary>') is None

    def test_instruction_uses_sentinel_examples(self):
        d = self._d()
        for mode in ("first", "continue"):
            instr = d.render_instruction(mode)
            assert "[[THINK]]" not in instr
            assert "[[NOTE]]" in instr
            assert "[[ANSWER finish=Y]]" in instr and "[[ANSWER finish=N]]" in instr
            assert "<thinking>" not in instr
            assert "<summary" not in instr
            assert "<result>" not in instr

    def test_legacy_xml_semantic_fallback_via_chain(self):
        """存量 XML 语义段由兜底链（native → text → xml）解析（thinking 除外）。"""
        from crescent.execution.agent_parts.response_parser import ResponseParserMixin

        mixin = ResponseParserMixin()
        engine = MagicMock()
        engine.get_tool_dialect = MagicMock(
            return_value=DialectRegistry.get().get_dialect("native")
        )
        mixin._llm_engine = engine
        resp = '<summary persist="true">关键结论</summary>'
        parsed = mixin._parse_llm_response(resp)
        assert parsed.get("thinking") == ""
        assert parsed.get("summary") == "关键结论"
        assert parsed.get("summary_persist") is True


# ═══════════════════════════════════════════════════════════════════════════════
# 流式聚合器
# ═══════════════════════════════════════════════════════════════════════════════


class TestNativeStreamAggregator:
    def test_index_bucketing_with_interleaved_deltas(self):
        alloc = SegmentIdAllocator()
        agg = NativeStreamAggregator(allocator=alloc)
        events = []
        # content 与 tool_calls 交错到达（协议允许）
        events += agg.feed_tool_call_delta(
            [{"index": 0, "id": "call_a", "name": "web_search", "arguments": '{"q":'}]
        )
        events += agg.feed_tool_call_delta([{"index": 0, "arguments": '"北京"}'}])
        events += agg.feed_tool_call_delta(
            [{"index": 1, "id": "call_b", "name": "file_read", "arguments": '{"p":"/a"}'}]
        )
        agg.feed_finish_reason("tool_calls")
        agg.feed_usage({"prompt_tokens": 5, "completion_tokens": 3})

        opens = [e for e in events if e["type"] == "segment_open"]
        assert len(opens) == 2
        assert opens[0]["kind"] == "tool_call"

        calls = agg.get_calls()
        assert len(calls) == 2
        assert calls[0]["tool_name"] == "web_search"
        assert calls[0]["tool_params"] == {"q": "北京"}  # 跨 chunk 分片拼接
        assert calls[0]["tool_call_id"] == "call_a"
        assert calls[1]["tool_name"] == "file_read"
        assert agg.finish_reason == "tool_calls"
        assert agg.usage["prompt_tokens"] == 5

    def test_finish_emits_segment_close(self):
        alloc = SegmentIdAllocator()
        agg = NativeStreamAggregator(allocator=alloc)
        agg.feed_tool_call_delta([{"index": 0, "name": "web_search"}])
        closes = agg.finish()
        assert len(closes) == 1
        assert closes[0]["type"] == "segment_close"
        assert closes[0]["kind"] == "tool_call"


# ═══════════════════════════════════════════════════════════════════════════════
# TaskAgent native 分支端到端
# ═══════════════════════════════════════════════════════════════════════════════


def _make_agent(tool_impl=None, native=True) -> tuple[TaskAgent, list, list]:
    """构造 native 方言测试用 TaskAgent，并记录执行与发往前端的事件。"""
    llm = AsyncMock()
    # 决议方言：native（同步方法，不能用 AsyncMock）
    llm.get_tool_dialect = MagicMock(return_value=DialectRegistry.get().get_dialect("native"))
    llm.get_last_usage = MagicMock(
        return_value={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    )

    agent = TaskAgent(
        llm_engine=llm,
        context_manager=MagicMock(),
        context_pipeline=AsyncMock(),
        tool_manager=MagicMock(),
        plugin_manager=AsyncMock(),
        task_registry=MagicMock(),
        storage_manager=AsyncMock(),
        event_bus=AsyncMock(),
    )
    agent._plugin_manager.fire.return_value = MagicMock(blocked=False)

    executed: list[tuple[str, dict]] = []
    events: list[dict] = []

    async def _handle(tool_name, params, task=None):
        executed.append((tool_name, dict(params)))
        if tool_impl is not None:
            await tool_impl(tool_name, params)
        return {
            "success": True,
            "llm_feedback": f"[执行成功] {tool_name}",
            "full_call_info": f"[工具调用] {tool_name}({params})\n[执行成功] ok",
            "full_call_info_full": f"[执行成功] {tool_name}",
        }

    agent._handle_tool_call = _handle
    return agent, executed, events


def _mock_stream_result(deltas: list[dict]) -> AsyncMock:
    """构造返回 StreamDelta 异步生成器的 mock LLM.chat。"""
    llm = AsyncMock()

    async def _gen():
        for d in deltas:
            sd = StreamDelta(
                text=d.get("text", ""),
                tool_call_delta=d.get("tc"),
                reasoning_content=d.get("reasoning", ""),
                finish_reason=d.get("fr"),
                usage=d.get("usage"),
            )
            yield sd

    llm.chat.return_value = _gen()
    return llm


class TestTaskAgentNative:
    @pytest.mark.asyncio
    async def test_structured_tool_calls_executed_with_call_id(self):
        agent, executed, events = _make_agent()
        deltas = [
            {"reasoning": "查天气"},
            {"tc": [{"index": 0, "id": "call_a", "name": "web_search", "arguments": '{"q":'}]},
            {"tc": [{"index": 0, "arguments": '"北京"}'}]},
            {"tc": [{"index": 1, "id": "call_b", "name": "file_read", "arguments": '{"path":"/a"}'}]},  # noqa: E501
            {"fr": "tool_calls", "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},  # noqa: E501
        ]
        agent._llm.chat = _mock_stream_result(deltas).chat
        # context 构造轻量 stub
        ctx = SimpleNamespace(
            messages=[SimpleNamespace(role="user", text_content="你好", content="你好")],
            tool_definitions=[{"type": "function", "function": {"name": "web_search"}}],
        )
        agent._pipeline.assemble = AsyncMock(return_value=ctx)

        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop_result = None
        async for evt in agent._execute_loop_stream(task, 0, [], None):
            if evt.get("type") == "_loop_result":
                loop_result = evt["_loop"]

        assert [n for n, _ in executed] == ["web_search", "file_read"]
        assert executed[0][1] == {"q": "北京"}
        # executes 记录 tool_call_id / raw_arguments（协议配对）
        assert loop_result.executes[0]["tool_call_id"] == "call_a"
        assert loop_result.executes[0]["raw_arguments"] == '{"q":"北京"}'
        assert loop_result.executes[1]["tool_call_id"] == "call_b"
        # usage 从末尾 StreamDelta 提取（不依赖 _last_usage 旁路）
        assert loop_result.prompt_tokens == 10
        assert loop_result.completion_tokens == 5
        # thinking 由 reasoning_content 提供；本轮无 ANSWER → result 为空
        assert loop_result.thinking["thinking"] == "查天气"
        assert loop_result.thinking["result"] == ""
        assert loop_result.thinking["result_finish"] is None

    @pytest.mark.asyncio
    async def test_native_tool_round_keeps_real_process_note(self):
        """对照：native 工具轮真有 [[ANSWER finish=N]] 过程说明时，result 照常保留。

        判据是「result 与 thinking 相等」而非「result 非空」——真过程说明的内容
        与思考段不同，不能被上面的修正误清。

        ⚠️ 开哨兵是**行首锚定**的（要求 `[[ANSWER...]]` 出现在行首、仅容忍前导
        空白，见 `tool_dialects/text.py` 的 `_ANSWER_OPEN_RE`），段间必须换行——
        这也是提示词要求的输出形态。
        """
        agent, executed, events = _make_agent()
        deltas = [
            {"reasoning": "查天气", "text": "[[ANSWER finish=N]]稍等，我去查一下～[[/ANSWER]]"},  # noqa: E501
            {"tc": [{"index": 0, "id": "call_a", "name": "web_search", "arguments": '{"q":"北京"}'}]},  # noqa: E501
            {"fr": "tool_calls"},
        ]
        agent._llm.chat = _mock_stream_result(deltas).chat
        ctx = SimpleNamespace(
            messages=[SimpleNamespace(role="user", text_content="你好", content="你好")],
            tool_definitions=[{"type": "function", "function": {"name": "web_search"}}],
        )
        agent._pipeline.assemble = AsyncMock(return_value=ctx)

        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop_result = None
        async for evt in agent._execute_loop_stream(task, 0, [], None):
            if evt.get("type") == "_loop_result":
                loop_result = evt["_loop"]

        assert [n for n, _ in executed] == ["web_search"]
        assert loop_result.thinking["result"] == "稍等，我去查一下～"
        assert loop_result.thinking["result_finish"] is False

    @pytest.mark.asyncio
    async def test_native_chat_gets_tools_and_structured(self):
        agent, _, _ = _make_agent()
        ctx = SimpleNamespace(
            messages=[SimpleNamespace(role="user", text_content="hi", content="hi")],
            tool_definitions=[{"type": "function", "function": {"name": "web_search"}}],
        )
        agent._pipeline.assemble = AsyncMock(return_value=ctx)
        agent._llm.chat = _mock_stream_result(
            [{"text": "[[ANSWER]]好的[[/ANSWER]]", "usage": {"total_tokens": 3}}]
        ).chat
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        async for _ in agent._execute_loop_stream(task, 0, [], None):
            pass
        # native：tools 传入 API、structured=True
        kwargs = agent._llm.chat.call_args.kwargs
        assert kwargs["tools"] == ctx.tool_definitions
        assert kwargs["structured"] is True

    @pytest.mark.asyncio
    async def test_delegation_tag_ends_loop_and_rejects_with_tool_calls(self):
        """delegation 与普通 tool_calls 互斥：同时出现时拒绝创建 delegation。"""
        agent, executed, _ = _make_agent()
        deltas = [
            {
                "text": (
                    "[[DELEGATE type=sub_agent]]\n"
                    '{"agents": [{"id": "a", "goal": "查北京天气"}], "max_parallel": 1}\n'
                    "[[/DELEGATE]]"
                )
            },
            {"tc": [{"index": 0, "id": "call_x", "name": "web_search", "arguments": "{}"}]},
            {"fr": "tool_calls", "usage": {"total_tokens": 5}},
        ]
        agent._llm.chat = _mock_stream_result(deltas).chat
        agent._task_queue = None  # 无队列：delegation 提交失败路径
        ctx = SimpleNamespace(
            messages=[SimpleNamespace(role="user", text_content="hi", content="hi")],
            tool_definitions=[],
        )
        agent._pipeline.assemble = AsyncMock(return_value=ctx)
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        async for _ in agent._execute_loop_stream(task, 0, [], None):
            pass
        # 互斥：delegation + 普通 tool_calls → 拒绝 delegation，不执行任何工具
        assert executed == []

    @pytest.mark.asyncio
    async def test_delegation_submits_children_and_enters_waiting(self):
        """delegation 单独出现：提交子 Agent、记录状态、父任务 waiting_children。"""
        from crescent.execution.task_queue import QueueEntry
        from crescent.models.task import TaskStatus

        agent, executed, _ = _make_agent()
        deltas = [
            {
                "text": (
                    "[[DELEGATE type=sub_agent]]\n"
                    '{"agents": [{"id": "a", "goal": "查北京天气"}, '
                    '{"id": "b", "goal": "查上海天气"}], "max_parallel": 2}\n'
                    "[[/DELEGATE]]"
                )
            },
            {"fr": "stop", "usage": {"total_tokens": 5}},
        ]
        agent._llm.chat = _mock_stream_result(deltas).chat
        # 模拟 task_queue：submit 记录条目并返回 running
        task_queue = AsyncMock()
        submitted: list[QueueEntry] = []

        async def _fake_submit(entry):
            submitted.append(entry)
            return {"status": "running", "task_id": entry.task_id}

        task_queue.submit = _fake_submit
        agent._task_queue = task_queue
        agent._delegation_watcher = MagicMock()
        ctx = SimpleNamespace(
            messages=[SimpleNamespace(role="user", text_content="hi", content="hi")],
            tool_definitions=[],
        )
        agent._pipeline.assemble = AsyncMock(return_value=ctx)
        agent._storage.save_task = AsyncMock()

        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop_result = None
        async for evt in agent._execute_loop_stream(task, 0, [], None):
            if evt.get("type") == "_loop_result":
                loop_result = evt["_loop"]

        # 两个子 Agent 提交到 TaskQueue（独立异步调度）
        assert len(submitted) == 2
        assert all(e.task.metadata.get("is_sub_agent") for e in submitted)
        assert all(e.task.metadata.get("delegation_id") for e in submitted)
        assert all(e.task.parent_id == "t1" for e in submitted)
        # delegation 记录（独立于 executes）持久化到父任务 metadata
        delegations = task.metadata["delegations"]
        assert len(delegations) == 1
        assert len(delegations[0]["child_task_ids"]) == 2
        assert delegations[0]["status"] == "running"
        # 父任务进入 waiting_children（当前 loop 终止，不继续执行工具）
        assert task.status == TaskStatus.WAITING_CHILDREN
        assert loop_result.execute == {}
        assert loop_result.executes == []
        assert loop_result.waiting_children is True
        assert loop_result.delegations[0]["delegation_id"]
        assert executed == []

    @pytest.mark.asyncio
    async def test_non_stream_chat_result_fallback(self):
        """非流式 ChatResult 降级路径：P1 契约，tool_calls 正确落 executes。"""
        from crescent.core.llm_engine import ChatResult

        agent, executed, _ = _make_agent()
        result = ChatResult(
            text="[[THINK]]规划[[/THINK]][[NOTE]]开始[[/NOTE]]",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "web_search",
                        "arguments": '{"q": "北京"}',
                    },
                }
            ],
            usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            finish_reason="tool_calls",
        )
        agent._llm.chat.return_value = result
        ctx = SimpleNamespace(
            messages=[SimpleNamespace(role="user", text_content="hi", content="hi")],
            tool_definitions=[],
        )
        agent._pipeline.assemble = AsyncMock(return_value=ctx)
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop_result = None
        async for evt in agent._execute_loop_stream(task, 0, [], None):
            if evt.get("type") == "_loop_result":
                loop_result = evt["_loop"]
        assert [n for n, _ in executed] == ["web_search"]
        assert loop_result.executes[0]["tool_call_id"] == "call_1"
        assert loop_result.prompt_tokens == 3


# ═══════════════════════════════════════════════════════════════════════════════
# ContextManager native 回灌
# ═══════════════════════════════════════════════════════════════════════════════


class TestContextManagerNativeReplay:
    @staticmethod
    def _manager(tool_result_max_chars: int = 2000):
        from crescent.capability.context.context_manager import ContextManager

        cm = ContextManager.__new__(ContextManager)
        cm._config = SimpleNamespace(tool_result_max_chars=tool_result_max_chars)
        cm._llm_engine = None
        return cm

    def test_one_loop_renders_assistant_plus_tool_messages(self):
        cm = self._manager()
        d = DialectRegistry.get().get_dialect("native")
        loop = AgentLoop(
            loop_index=1,
            thinking={"thinking": "计划", "result": ""},
            summary="读取文档",
            executes=[
                {
                    "tool_name": "file_read",
                    "tool_params": {"path": "/a.md"},
                    "tool_call_id": "call_1",
                    "raw_arguments": '{"path": "/a.md"}',
                    "tool_result": "[工具调用] file_read\n[执行成功] 内容A",
                    "success": True,
                },
                {
                    "tool_name": "file_read",
                    "tool_params": {"path": "/b.md"},
                    "tool_call_id": "call_2",
                    "raw_arguments": '{"path": "/b.md"}',
                    "tool_result": "[工具调用] file_read\n[执行成功] 内容B",
                    "success": True,
                },
            ],
        )
        msgs = cm._build_detail_loop_messages([loop], dialect=d)
        # 1 条 assistant + 2 条 role="tool"（不得合并成一条 user）
        assert len(msgs) == 3
        assistant = msgs[0]
        assert assistant.role == "assistant"
        assert len(assistant.tool_calls) == 2
        assert assistant.tool_calls[0]["id"] == "call_1"
        assert assistant.tool_calls[0]["function"]["name"] == "file_read"
        assert assistant.tool_calls[0]["function"]["arguments"] == '{"path": "/a.md"}'
        for i, m in enumerate(msgs[1:], start=1):
            assert m.role == "tool"
            assert m.tool_call_id == f"call_{i}"
            assert "内容" in m.content


# ═══════════════════════════════════════════════════════════════════════════════
# native 下工具定义不再进消息上下文（只走 API tools 参数）
# ═══════════════════════════════════════════════════════════════════════════════


class TestNativeContextNoToolDocs:
    """native 方言：文本工具文档（system 固定层 / 尾部动态层）不再注入消息。

    工具定义只经 `tool_definitions`（API `tools` 参数）承载，避免双份定义
    （设计大纲 §4.6：schema 是 native 的单一事实来源）。列表为**一次性下发的
    全量可见工具**（不做渐进式披露），任务内字节固定以保 KV Cache 前缀。
    """

    def _native_cm(self):
        from crescent.capability.context.context_manager import ContextManager
        from crescent.models.context import CompressionConfig

        cm = ContextManager.__new__(ContextManager)
        engine = AsyncMock()
        engine.get_tool_dialect = MagicMock(
            return_value=DialectRegistry.get().get_dialect("native")
        )
        engine.get_context_window = MagicMock(return_value=128000)
        cm._llm_engine = engine
        cm._storage = AsyncMock()
        cm._memory_store = SimpleNamespace(version=0)
        cm._config = CompressionConfig()
        cm._image_storage = None
        cm._supports_multimodal = False
        cm._last_memory_version = 0
        cm._stable_cache = {}
        tm = MagicMock()
        # get_schemas 按入参顺序回填 schema，便于断言工具列表内容与顺序
        tm.get_schemas.side_effect = lambda names: [
            {"type": "function", "function": {"name": n}} for n in names
        ]
        tm.get_channel_unsupported_names.return_value = set()
        tm.get_visible_tool_names.return_value = ["http_request", "web_search"]
        cm._tool_manager = tm
        return cm

    @pytest.mark.asyncio
    async def test_build_native_messages_have_no_tool_docs(self):
        from crescent.models.context import StableContext

        cm = self._native_cm()
        stable_ctx = StableContext(
            system_prompt="## 人设\n你是助手",
            user_memory_text="",
            workspace_memory_text="",
            skill_guidance="",
            tool_schemas=[
                {"type": "function", "function": {"name": "web_search"}}
            ],
            stable_tool_names=["web_search"],
            blocked_tool_names=[],
        )
        task = Task(
            task_id="t1", user_id="u1", session_id="", workspace_id="ws1",
            description="查北京天气",
        )
        ctx = await cm.build(task, stable_ctx=stable_ctx)

        all_text = "\n".join(m.text_content for m in ctx.messages)
        # 消息内不得出现文本工具定义
        assert "可用工具" not in all_text
        assert "补充可用工具" not in all_text
        assert "参数说明" not in all_text
        assert "web_search" not in all_text
        # 尾部是 native 短版指令（无工具格式示范）
        assert "[[TOOL" not in all_text
        # tool_definitions（API tools）为一次性下发的全量可见工具
        names = [t["function"]["name"] for t in ctx.tool_definitions]
        assert names == ["http_request", "web_search"]

    @pytest.mark.asyncio
    async def test_stable_context_native_omits_tool_text_docs(self):
        """固定层 system prompt：native 不含工具文档文本；text 方言保留。"""
        cm = self._native_cm()
        tool_instruction = "## 可用工具\n### web_search\n说明: 搜索。\n参数: ..."
        schema = {"type": "function", "function": {"name": "web_search"}}
        cm._load_workspace_persona = AsyncMock(return_value="## 人设\n你是助手")
        cm._load_user_memories = AsyncMock(return_value="")
        cm._resolve_workspace_context = AsyncMock(return_value=("", "", None, None))
        cm._resolve_stable_tools = AsyncMock(
            return_value=("", [schema], ["web_search"], tool_instruction)
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="w1")

        native = DialectRegistry.get().get_dialect("native")
        stable_native = await cm._build_stable_context(task, dialect=native)
        assert "可用工具" not in stable_native.system_prompt
        assert "web_search" not in stable_native.system_prompt
        # schema 仍在（供 API tools 使用）
        assert stable_native.tool_schemas == [schema]

        text = DialectRegistry.get().get_dialect("text")
        stable_text = await cm._build_stable_context(task, dialect=text)
        assert "可用工具" in stable_text.system_prompt

    @pytest.mark.asyncio
    async def test_native_tool_defs_are_full_visible_set(self):
        """native 不做渐进式披露：一次性下发全量可见工具，动态层不参与。

        可见性完全由既有门控决定 —— blocked_tool_names（工作区黑名单 ∪ 权限
        级别禁止集）+ 渠道门控。非稳定层工具（过去靠动态层补的那部分）同样
        在一次下发中可见。
        """
        from crescent.models.context import StableContext

        cm = self._native_cm()
        cm._tool_manager.get_visible_tool_names.return_value = [
            "data_query",
            "http_request",
            "web_search",
        ]
        stable_ctx = StableContext(
            system_prompt="## 人设\n你是助手",
            tool_schemas=[{"type": "function", "function": {"name": "web_search"}}],
            stable_tool_names=["web_search"],
            blocked_tool_names=["memory_manager"],
        )
        # 动态层即便产出工具也不影响 API tools（native 已不消费它）
        cm._resolve_dynamic_tool_names = MagicMock(return_value=["dynamic_tool"])
        task = Task(
            task_id="t1", user_id="u1", session_id="", workspace_id="ws1",
            description="任务",
        )
        ctx = await cm.build(task, stable_ctx=stable_ctx)

        names = [t["function"]["name"] for t in ctx.tool_definitions]
        assert names == ["data_query", "http_request", "web_search"]
        assert "dynamic_tool" not in names
        # 门控集合（工作区黑名单 ∪ 渠道不支持）传入可见集解析
        excluded = cm._tool_manager.get_visible_tool_names.call_args[0][0]
        assert excluded == {"memory_manager"}
        # 消息内仍无文本工具定义
        all_text = "\n".join(m.text_content for m in ctx.messages)
        assert "可用工具" not in all_text
        assert "dynamic_tool" not in all_text

    @pytest.mark.asyncio
    async def test_native_tool_defs_identical_across_loops(self):
        """KV Cache 前缀稳定性：工具列表在任务内跨轮字节一致。

        过去动态层每轮换血（滑窗 + 关键词匹配）都会让 API tools 段断裂，且
        断裂点位于 prompt 最前部（tools 先于全部消息），使其后全部消息历史
        无法命中缓存。改为全量固定下发后，序列化字节跨轮完全一致。
        """
        import json as _json

        from crescent.models.context import StableContext

        cm = self._native_cm()
        cm._tool_manager.get_visible_tool_names.return_value = [
            "file_grep",
            "file_read",
            "http_request",
            "web_fetch",
        ]
        stable_ctx = StableContext(
            system_prompt="## 人设",
            tool_schemas=[{"type": "function", "function": {"name": "file_read"}}],
            stable_tool_names=["file_read"],
            blocked_tool_names=[],
        )
        task = Task(
            task_id="t1", user_id="u1", session_id="", workspace_id="ws1",
            description="任务",
        )

        ctx0 = await cm.build(task, stable_ctx=stable_ctx)
        # 动态层换血：旧实现下这一步会让 tools 段每轮断裂
        cm._resolve_dynamic_tool_names = MagicMock(return_value=["web_fetch"])
        ctx1 = await cm.build(task, stable_ctx=stable_ctx)

        assert _json.dumps(ctx0.tool_definitions, ensure_ascii=False) == _json.dumps(
            ctx1.tool_definitions, ensure_ascii=False
        )


# ═══════════════════════════════════════════════════════════════════════════════
# Provider 结构化流式提取
# ═══════════════════════════════════════════════════════════════════════════════


class _FakeResp:
    status_code = 200

    def raise_for_status(self) -> None:
        pass

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeStreamCM:
    def __init__(self, lines):
        self._resp = _FakeResp()
        self._resp._lines = lines

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *args):
        return False


class TestProviderStructuredStream:
    def _provider(self, lines):
        from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider

        p = BaseOpenAICompatibleProvider(api_key="k", model="m")
        p._client = MagicMock()
        p._client.stream.return_value = _FakeStreamCM(lines)
        return p

    @pytest.mark.asyncio
    async def test_stream_yields_streamdelta_with_tool_calls(self):
        lines = [
            'data: {"choices": [{"delta": {"content": "<thinking>x"}, "finish_reason": null}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "web_search", "arguments": "{\\"q\\":"}}]}, "finish_reason": null}]}',  # noqa: E501
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\\"北京\\"}"}}]}, "finish_reason": null}]}',  # noqa: E501
            'data: {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}',
            'data: {"usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}',
            "data: [DONE]",
        ]
        p = self._provider(lines)
        deltas = []
        async for d in p._chat_stream({"model": "m", "stream": True}, structured=True):
            deltas.append(d)
        texts = "".join(d.text for d in deltas if d.text)
        assert texts == "<thinking>x"
        # tool_call 分片按 index 组装
        assert deltas[1].tool_call_delta[0]["id"] == "call_a"
        assert deltas[1].tool_call_delta[0]["name"] == "web_search"
        assert deltas[2].tool_call_delta[0]["arguments"] == '"北京"}'
        assert any(d.finish_reason == "tool_calls" for d in deltas)
        assert deltas[-1].usage["prompt_tokens"] == 5

    @pytest.mark.asyncio
    async def test_stream_non_structured_yields_text_only(self):
        lines = [
            'data: {"choices": [{"delta": {"content": "普通文本"}, "finish_reason": null}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "x", "function": {"name": "web_search"}}]}, "finish_reason": null}]}',  # noqa: E501
            "data: [DONE]",
        ]
        p = self._provider(lines)
        tokens = []
        async for t in p._chat_stream({"model": "m", "stream": True}, structured=False):
            tokens.append(t)
        # 非结构化：只 yield content 文本，tool_calls 被忽略（text 方言路径不变）
        assert tokens == ["普通文本"]

    @pytest.mark.asyncio
    async def test_non_stream_returns_chatresult_when_structured(self):
        from crescent.core.providers.base_openai import BaseOpenAICompatibleProvider

        p = BaseOpenAICompatibleProvider(api_key="k", model="m")
        resp = _FakeResp()
        resp._json = {
            "choices": [
                {
                    "message": {
                        "content": "<summary>查了</summary>",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "web_search", "arguments": '{"q": "x"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        resp.json = lambda: resp._json
        p._request_with_retry = AsyncMock(return_value=resp)
        result = await p._chat_non_stream({"model": "m"}, structured=True)
        assert isinstance(result, ChatResult)
        assert result.tool_calls[0]["id"] == "call_1"
        assert result.finish_reason == "tool_calls"
        # 非结构化：返回纯文本
        result2 = await p._chat_non_stream({"model": "m"}, structured=False)
        assert result2 == "<summary>查了</summary>"
