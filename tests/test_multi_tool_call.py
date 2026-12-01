"""单轮多工具调用（Multi-Tool-Call per Turn）单元测试。

对应 docs/审查与方案/单轮多工具调用支持方案.md §7 验证清单。

背景：LLM 在一次响应里连续输出多个 `[[TOOL]]` 块时，旧实现只用 `search`
取首个执行，其余**静默丢弃**（无日志、无提示），且由于回灌的 assistant 消息
是结构化重渲染，丢弃不留痕迹，模型只能靠自己的规划记忆补发。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.core.tool_dialects.text import TextDialect
from crescent.execution.task_agent import SPAWN_SUB_TASKS, TaskAgent
from crescent.models.task import AgentLoop, Task, agent_loop_to_dict, loop_executes

# ── 测试夹具 ────────────────────────────────────────────────────────────────

#: 2026-08-30 日志中 LLM 的真实输出（logs/crescent.log.2026-08-30:904-916）。
#: 旧实现只执行第 1 个 file_read，第 3 个文件拖到 Loop 10 才被读到。
LOG_RESPONSE = """[[THINK]]
已确认目录结构。接下来读取两份核心调研文档：《开源AI记忆方案调研.md》和《AI_Agent技术调研_2026-08.md》。
[[/THINK]]
[[NOTE]]已定位到3个AI记忆相关文件，开始读取内容。[[/NOTE]]
[[TOOL file_read]]
{"path": "/home/user/docs/开源AI记忆方案调研.md"}
[[/TOOL]]
[[TOOL file_read]]
{"path": "/home/user/docs/AI_Agent技术调研_2026-08.md"}
[[/TOOL]]
[[TOOL file_read]]
{"path": "/home/user/docs/.workbuddy/memory/2026-08-03.md"}
[[/TOOL]]
"""


def _make_agent(tool_impl=None) -> tuple[TaskAgent, list]:
    """构造测试用 TaskAgent，并记录实际执行的工具调用。"""
    agent = TaskAgent(
        llm_engine=AsyncMock(),
        context_manager=AsyncMock(),
        context_pipeline=AsyncMock(),
        tool_manager=MagicMock(),
        plugin_manager=AsyncMock(),
        task_registry=MagicMock(),
        storage_manager=AsyncMock(),
        event_bus=AsyncMock(),
    )
    # on_tool_call / on_tool_result 钩子默认放行
    agent._plugin_manager.fire.return_value = MagicMock(blocked=False)

    executed: list[tuple[str, dict]] = []

    async def _handle(tool_name, params, task=None):
        # 先记录「已尝试」，再执行：异常调用也要出现在记录里
        executed.append((tool_name, dict(params)))
        if tool_impl is not None:
            await tool_impl(tool_name, params)
        return {
            "success": True,
            "llm_feedback": f"[执行成功] {tool_name}",
            "full_call_info": f"[工具调用] {tool_name}({params})\n[执行成功] ok",
        }

    agent._handle_tool_call = _handle
    return agent, executed


def _make_ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.data = {}
    return ctx


# ═══════════════════════════════════════════════════════════════════════════════
# 方言层：复数解析
# ═══════════════════════════════════════════════════════════════════════════════


class TestDialectParseMultiple:
    """验证清单 1 / 2 / 3：复数解析、顺序、参数体防护。"""

    def test_parse_three_calls_in_order(self):
        """一次响应含 3 个调用 → 全部解析，顺序与输出一致。"""
        calls = TextDialect().parse_tool_calls(LOG_RESPONSE)
        assert len(calls) == 3
        assert [c["tool_name"] for c in calls] == ["file_read"] * 3
        assert [c["tool_params"]["path"].split("/")[-1] for c in calls] == [
            "开源AI记忆方案调研.md",
            "AI_Agent技术调研_2026-08.md",
            "2026-08-03.md",
        ]

    def test_parse_tool_call_returns_first_for_compat(self):
        """兼容路径仍然只返回首个。"""
        one = TextDialect().parse_tool_call(LOG_RESPONSE)
        assert one["tool_params"]["path"].endswith("开源AI记忆方案调研.md")

    def test_body_containing_close_sentinel_not_split(self):
        """R1：参数体含 `[[/TOOL]]` 字面量时不得误切块。"""
        text = (
            '[[TOOL file_write]]\n'
            '{"path": "/tmp/a.md", "content": "示例 [[TOOL x]]\\n[[/TOOL]] 结束"}\n'
            '[[/TOOL]]\n'
            '[[TOOL file_read]]\n'
            '{"path": "/tmp/b.md"}\n'
            '[[/TOOL]]'
        )
        calls = TextDialect().parse_tool_calls(text)
        assert len(calls) == 2
        assert calls[0]["tool_name"] == "file_write"
        # 字面量必须完整保留在参数里
        assert "[[/TOOL]]" in calls[0]["tool_params"]["content"]
        assert calls[1]["tool_params"]["path"] == "/tmp/b.md"

    def test_missing_close_sentinel_does_not_swallow_next_block(self):
        """首块闭哨兵缺失时，后续块不得被吞进首块。"""
        text = (
            '[[TOOL file_read]]\n'
            '{"path": "/tmp/a.md"}\n'
            '[[TOOL file_list]]\n'
            '{"path": "/tmp"}\n'
            '[[/TOOL]]'
        )
        calls = TextDialect().parse_tool_calls(text)
        assert [c["tool_name"] for c in calls] == ["file_read", "file_list"]
        assert calls[0]["tool_params"]["path"] == "/tmp/a.md"

    def test_malformed_json_falls_back_to_empty_params(self):
        """参数 JSON 非法时保持旧行为：解析为 {} 而非丢掉整个调用。"""
        text = '[[TOOL file_read]]\n{"path": "/a.md",,}\n[[/TOOL]]'
        calls = TextDialect().parse_tool_calls(text)
        assert len(calls) == 1
        assert calls[0]["tool_params"] == {}

    def test_xml_dialect_parses_multiple(self):
        """xml 兜底方言同样支持复数解析。"""
        from crescent.core.tool_dialects.xml import XMLDialect

        text = (
            '<tool_call><name>file_read</name>'
            '<params>{"path":"/a"}</params></tool_call>\n'
            '<tool_call><name>file_read</name>'
            '<params>{"path":"/b"}</params></tool_call>'
        )
        calls = XMLDialect().parse_tool_calls(text)
        assert [c["tool_params"]["path"] for c in calls] == ["/a", "/b"]

    def test_no_calls_returns_empty(self):
        assert TextDialect().parse_tool_calls("[[ANSWER]]你好[[/ANSWER]]") == []


# ═══════════════════════════════════════════════════════════════════════════════
# 规划：裁剪规则
# ═══════════════════════════════════════════════════════════════════════════════


class TestPlanToolCalls:
    """验证清单 5 / 7：spawn 独占、数量上限。

    「写类独占」裁剪已移除（doc 09）：串行执行下同轮调用严格按模型顺序
    执行，不存在读写乱序，强制裁剪只剩误伤成本。写+读混合批次应全部执行。
    """

    @staticmethod
    def _plan(calls):
        return TaskAgent._plan_tool_calls(calls)

    def test_spawn_exclusive(self):
        """spawn_sub_tasks 必须独占一轮。"""
        calls = [
            {"tool_name": "file_read", "tool_params": {"path": "/a"}},
            {"tool_name": SPAWN_SUB_TASKS, "tool_params": {"agents": []}},
            {"tool_name": "file_read", "tool_params": {"path": "/b"}},
        ]
        planned, notice = self._plan(calls)
        assert [c["tool_name"] for c in planned] == [SPAWN_SUB_TASKS]
        assert "独占" in notice and "2" in notice

    def test_mixed_write_and_reads_all_executed(self):
        """写+读混合批次全部执行（写类独占裁剪已移除，doc 09）。

        旧行为：file_write 触发独占，同轮 2 个 file_read 被裁剪
        （culled_by_planner）——2026-09-18 事故 2026091819183480340174 的
        放大机制。
        """
        calls = [
            {"tool_name": "file_read", "tool_params": {"path": "/a"}},
            {"tool_name": "file_write", "tool_params": {"path": "/b", "content": "x"}},
            {"tool_name": "file_read", "tool_params": {"path": "/c"}},
        ]
        planned, notice = self._plan(calls)
        assert [c["tool_name"] for c in planned] == ["file_read", "file_write", "file_read"]
        assert notice == ""

    def test_plain_reads_all_executed(self):
        """互不依赖的只读调用全部执行，无裁剪提示。"""
        calls = [{"tool_name": "file_read", "tool_params": {"path": f"/{i}"}} for i in range(3)]
        planned, notice = self._plan(calls)
        assert len(planned) == 3
        assert notice == ""

    def test_readonly_command_batches_with_reads(self):
        """只读命令与只读调用同轮全部执行。

        回归锁：2026-09-17 日志 35d88408 中 `git log` 与 3 个只读调用同轮，
        3 个读被裁剪。
        """
        calls = [
            {
                "tool_name": "command_executor",
                "tool_params": {"command": "git log --oneline -5"},
            },
            {"tool_name": "file_read", "tool_params": {"path": "/a"}},
            {"tool_name": "file_grep", "tool_params": {"pattern": "*.md", "path": "/"}},
        ]
        planned, notice = self._plan(calls)
        assert [c["tool_name"] for c in planned] == [
            "command_executor",
            "file_read",
            "file_grep",
        ]
        assert notice == ""

    def test_write_command_batches_with_reads(self):
        """写命令与只读调用同轮全部执行（写类独占裁剪已移除，doc 09）。

        串行执行保证按模型顺序执行（rm 在 read 之后），无乱序风险。
        """
        calls = [
            {"tool_name": "file_read", "tool_params": {"path": "/a"}},
            {"tool_name": "command_executor", "tool_params": {"command": "rm -rf build/"}},
        ]
        planned, notice = self._plan(calls)
        assert [c["tool_name"] for c in planned] == ["file_read", "command_executor"]
        assert notice == ""

    def test_wrapped_readonly_command_batches_with_reads(self):
        """包装结构（xargs / find -exec / 循环）判为只读后与只读调用同轮执行。

        回归锁：2026-09-18 会话 b49e4623 中 `find ... | xargs wc -l` 被判 write，
        同轮 read_blob 与只读命令被连带裁剪（最终列表显示为红色"失败"）。
        """
        calls = [
            {
                "tool_name": "command_executor",
                "tool_params": {"command": 'find src -name "*.py" | xargs wc -l | tail -1'},
            },
            {"tool_name": "read_blob", "tool_params": {"ref_id": "x"}},
        ]
        planned, notice = self._plan(calls)
        assert [c["tool_name"] for c in planned] == ["command_executor", "read_blob"]
        assert notice == ""

    def test_max_limit_truncates_with_notice(self):
        """超出单轮上限时截断并回灌提示。"""
        from crescent.execution.agent_parts.response_parser import MAX_TOOLS_PER_LOOP

        calls = [
            {"tool_name": "file_read", "tool_params": {"path": f"/{i}"}}
            for i in range(MAX_TOOLS_PER_LOOP + 3)
        ]
        planned, notice = self._plan(calls)
        assert len(planned) == MAX_TOOLS_PER_LOOP
        assert "上限" in notice


# ═══════════════════════════════════════════════════════════════════════════════
# 执行：顺序 / 错误隔离 / 事件
# ═══════════════════════════════════════════════════════════════════════════════


class TestProcessToolCalls:
    """验证清单 3 / 4：顺序执行、错误隔离、事件编号。"""

    @pytest.mark.asyncio
    async def test_all_calls_executed_in_order(self):
        agent, executed = _make_agent()
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)
        parsed = {
            "tool_calls": [
                {"tool_name": "file_read", "tool_params": {"path": "/a"}},
                {"tool_name": "file_read", "tool_params": {"path": "/b"}},
                {"tool_name": "file_read", "tool_params": {"path": "/c"}},
            ]
        }
        events = []
        async for ev in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx()):
            events.append(ev)

        assert [name for name, _ in executed] == ["file_read"] * 3
        assert [p["path"] for _, p in executed] == ["/a", "/b", "/c"]
        # executes 是权威列表，execute 保留首条视图
        assert len(loop.executes) == 3
        assert loop.execute["tool_params"]["path"] == "/a"
        # call_index / call_total 与执行顺序一一对应
        assert [ex["call_index"] for ex in loop.executes] == [1, 2, 3]
        assert all(ex["call_total"] == 3 for ex in loop.executes)
        # 事件：start/end 成对且带编号
        starts = [e for e in events if e["type"] == "tool_start"]
        ends = [e for e in events if e["type"] == "tool_end"]
        assert len(starts) == len(ends) == 3
        assert [e["call_index"] for e in starts] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_error_isolation(self):
        """第 2 个调用抛异常，第 1、3 个仍成功（错误隔离）。"""

        async def boom(tool_name, params):
            if params.get("path") == "/b":
                raise RuntimeError("工具内部炸了")

        agent, executed = _make_agent(tool_impl=boom)
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)
        parsed = {
            "tool_calls": [
                {"tool_name": "file_read", "tool_params": {"path": "/a"}},
                {"tool_name": "file_read", "tool_params": {"path": "/b"}},
                {"tool_name": "file_read", "tool_params": {"path": "/c"}},
            ]
        }
        async for _ in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx()):
            pass

        assert len(executed) == 3  # 全部都尝试执行了
        assert [ex["success"] for ex in loop.executes] == [True, False, True]
        assert "工具内部炸了" in loop.executes[1]["tool_result"]
        # 首条仍是成功的那条，避免 execute 视图变成失败态
        assert loop.execute["success"] is True

    @pytest.mark.asyncio
    async def test_culled_calls_emit_tool_events(self):
        """被裁剪的调用补发 tool_start/tool_end(success=False)。

        回归锁：裁剪条目原先只进落盘记录、不发事件，实时视图看不到，
        与最终列表（agent_loops.executes）不一致——用户会以为"流式没显示、
        结果里却有红条"是 bug。

        裁剪源（2026-09-18 起）：写类独占已移除（doc 09），仅剩数量上限
        溢出——6 个只读调用，前 5 个执行、第 6 个被裁。
        """
        from crescent.execution.agent_parts.response_parser import MAX_TOOLS_PER_LOOP

        agent, executed = _make_agent()
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)
        n = MAX_TOOLS_PER_LOOP + 1
        parsed = {
            "tool_calls": [
                {
                    "tool_name": "file_read",
                    "tool_params": {"path": f"/{i}"},
                    "tool_call_id": f"c{i}",
                }
                for i in range(n)
            ]
        }
        events = [
            evt
            async for evt in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx())
        ]

        tool_events = [e for e in events if e["type"] in ("tool_start", "tool_end")]
        expected = []
        for _ in range(MAX_TOOLS_PER_LOOP):
            expected += [("tool_start", "file_read"), ("tool_end", "file_read")]
        # 被裁的第 6 个调用同样补发 start/end 事件（success=False）
        expected += [("tool_start", "file_read"), ("tool_end", "file_read")]
        assert [(e["type"], e["tool"]) for e in tool_events] == expected
        # 前 5 个真实执行：end 均成功
        for end_evt in tool_events[1::2][:MAX_TOOLS_PER_LOOP]:
            assert end_evt["success"] is True
        # 第 6 个被裁：补发的 start/end，带裁剪标记
        culled_end = tool_events[-1]
        assert culled_end["success"] is False
        assert culled_end["culled"] is True
        assert culled_end["error"] == "culled_by_planner"
        # 落盘记录与事件一致：全部都在，被裁的那条带裁剪标记
        assert [ex.get("error") for ex in loop.executes] == [
            ""
        ] * MAX_TOOLS_PER_LOOP + ["culled_by_planner"]
        # 被裁条目的结果文本与执行成功条目同格式：调用行打头（含原始参数），
        # 日志/落盘自描述，不必回头翻 assistant.tool_calls
        culled_text = loop.executes[-1]["tool_result"]
        assert culled_text.startswith(
            f'[工具调用] file_read({{"path":"/{MAX_TOOLS_PER_LOOP}"}})'
        )
        assert "该调用被系统裁剪（未执行）" in culled_text
        assert len(executed) == MAX_TOOLS_PER_LOOP  # 只真的执行了前 5 个

    @pytest.mark.asyncio
    async def test_culled_spawn_skips_events(self):
        """被裁的第二个 spawn 不发事件（避免前端建出幽灵子 Agent 批次容器）。"""
        from unittest.mock import AsyncMock

        agent, _ = _make_agent()
        agent._handle_spawn_sub_tasks = AsyncMock()  # 不真的拉起子任务
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)
        parsed = {
            "tool_calls": [
                {
                    "tool_name": SPAWN_SUB_TASKS,
                    "tool_params": {"agents": [{"goal": "a"}]},
                    "tool_call_id": "c1",
                },
                {
                    "tool_name": SPAWN_SUB_TASKS,
                    "tool_params": {"agents": [{"goal": "b"}]},
                    "tool_call_id": "c2",
                },
            ]
        }
        events = [
            evt
            async for evt in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx())
        ]

        starts = [e for e in events if e["type"] == "tool_start"]
        assert len(starts) == 1  # 只有被执行的 spawn 有事件
        # 被裁的 spawn 仍进入落盘记录（native 协议配对需要）
        assert any(ex.get("error") == "culled_by_planner" for ex in loop.executes)

    @pytest.mark.asyncio
    async def test_single_call_exception_propagates(self):
        """单调用异常必须冒泡：既有语义是「工具失败 → 任务 FAILED」。

        多调用才有错误隔离（保护其余调用）；单调用没有需要保护的调用，
        吞掉异常只会把失败伪装成成功。
        """

        async def boom(tool_name, params):
            raise RuntimeError("工具内部炸了")

        agent, _ = _make_agent(tool_impl=boom)
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)
        parsed = {"tool_calls": [{"tool_name": "file_read", "tool_params": {"path": "/a"}}]}
        with pytest.raises(RuntimeError, match="工具内部炸了"):
            async for _ in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx()):
                pass

    @pytest.mark.asyncio
    async def test_log_case_three_files_read_in_one_loop(self):
        """端到端：日志里那次真实响应 → 3 个文件在同一轮内全部读到。

        修复前：只执行第 1 个，第 3 个文件要等到 Loop 10。
        """
        agent, executed = _make_agent()
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)

        parsed = agent._parse_llm_response(LOG_RESPONSE, TextDialect())
        assert len(parsed["tool_calls"]) == 3

        async for _ in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx()):
            pass

        paths = [p["path"].split("/")[-1] for _, p in executed]
        assert paths == [
            "开源AI记忆方案调研.md",
            "AI_Agent技术调研_2026-08.md",
            "2026-08-03.md",
        ]

    @pytest.mark.asyncio
    async def test_truncation_notice_appended_to_last_result(self):
        """超限提示挂在本轮最后一条结果尾部（模型读工具结果时会看到）。"""
        from crescent.execution.agent_parts.response_parser import MAX_TOOLS_PER_LOOP

        agent, executed = _make_agent()
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)
        parsed = {
            "tool_calls": [
                {"tool_name": "file_read", "tool_params": {"path": f"/{i}"}}
                for i in range(MAX_TOOLS_PER_LOOP + 2)
            ]
        }
        async for _ in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx()):
            pass

        assert len(executed) == MAX_TOOLS_PER_LOOP
        assert "[系统提示]" in loop.executes[-1]["tool_result"]
        assert "上限" in loop.executes[-1]["tool_result"]

    @pytest.mark.asyncio
    async def test_single_call_unchanged(self):
        """单调用路径行为不变（executes 长度 1）。"""
        agent, executed = _make_agent()
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        loop = AgentLoop(loop_index=0)
        parsed = {"tool_calls": [{"tool_name": "file_read", "tool_params": {"path": "/a"}}]}
        async for _ in agent._process_tool_calls(task, 0, parsed, loop, _make_ctx()):
            pass
        assert len(loop.executes) == 1
        assert loop.execute == loop.executes[0]


# ═══════════════════════════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════════════════════════


class TestLoopExecutesCompat:
    """验证清单 9：旧数据兼容。"""

    def test_legacy_loop_with_only_execute(self):
        """旧数据只有 execute → loop_executes 退化为单元素列表。"""
        loop = AgentLoop(loop_index=0, execute={"tool_name": "file_read"})
        assert loop_executes(loop) == [{"tool_name": "file_read"}]

    def test_empty_loop(self):
        assert loop_executes(AgentLoop(loop_index=0)) == []

    def test_new_loop_prefers_executes(self):
        loop = AgentLoop(
            loop_index=0,
            execute={"tool_name": "first"},
            executes=[{"tool_name": "a"}, {"tool_name": "b"}],
        )
        assert [ex["tool_name"] for ex in loop_executes(loop)] == ["a", "b"]

    def test_agent_loop_to_dict_exposes_executes(self):
        loop = AgentLoop(
            loop_index=2,
            execute={"tool_name": "file_read", "tool_params": {"path": "/a"}},
            executes=[
                {"tool_name": "file_read", "tool_params": {"path": "/a"}},
                {"tool_name": "file_read", "tool_params": {"path": "/b"}},
            ],
        )
        d = agent_loop_to_dict(loop)
        assert len(d["executes"]) == 2
        # 首条视图字段保持向后兼容
        assert d["tool_name"] == "file_read"
        assert d["has_execute"] is True


class TestLoopPersistenceRoundtrip:
    """单轮多调用的持久化往返：get_task_with_loops 必须还原 executes。

    回归：storage 层加载 agent_loops 时只还原 `execute`（首条视图），
    `executes`（本轮全部执行）缺失 → 重载后 loop_executes 回退到单条，
    前端经 /messages 回放只显示一次工具调用（native 并行调用暴露）。
    """

    @pytest.mark.asyncio
    async def test_get_task_with_loops_restores_executes(self, tmp_path):
        from crescent.storage.file_stores import FileAppendStore, FileStateStore
        from crescent.storage.storage_manager import StorageManager

        state_store = FileStateStore(str(tmp_path / "state"))
        append_store = FileAppendStore(str(tmp_path / "append"))
        sm = StorageManager(state_store, append_store, str(tmp_path))

        loop = AgentLoop(
            loop_index=0,
            thinking={"thinking": "计划", "result": ""},
            execute={"tool_name": "weather_query", "tool_params": {"city": "北京"}},
            executes=[
                {
                    "tool_name": "weather_query",
                    "tool_params": {"city": "北京"},
                    "tool_call_id": "call_1",
                },
                {
                    "tool_name": "weather_query",
                    "tool_params": {"city": "上海"},
                    "tool_call_id": "call_2",
                },
            ],
        )
        task = Task(
            task_id="t1",
            user_id="u1",
            session_id="s1",
            workspace_id="w1",
            agent_loops=[loop],
        )
        await sm.save_task(task)
        await sm.append_task_event(
            task,
            {
                "loop_index": 0,
                "phase": "tool_call",
                "thinking": loop.thinking,
                "summary": "",
                "token_usage": 5,
                "execute": loop.execute,
                "executes": loop.executes,
            },
        )

        loaded = await sm.get_task_with_loops("t1", "w1")
        assert loaded is not None and loaded.agent_loops
        # 本轮全部执行被还原（不只首条）
        assert len(loop_executes(loaded.agent_loops[0])) == 2
        # agent_loop_to_dict 暴露全部 executes（/messages 回放依据）
        d = agent_loop_to_dict(loaded.agent_loops[0])
        assert len(d["executes"]) == 2


# ═══════════════════════════════════════════════════════════════════════════════
# 循环守卫（R5 安全项）
# ═══════════════════════════════════════════════════════════════════════════════


class TestGuardCountsAllExecs:
    """验证清单 6：一轮塞多个调用不得绕过写类工具硬上限。

    2026-09-18 重构（doc 09）：硬上限只对写类计数（读类幂等不限，C4 修复），
    且排除被裁槽位（C2 修复）。
    """

    def test_many_calls_in_single_loop_trigger_limit(self):
        from crescent.execution.agent_parts.loop_guard import _TOOL_HARD_LIMIT_WRITE

        n = _TOOL_HARD_LIMIT_WRITE + 1
        loop = AgentLoop(
            loop_index=0,
            executes=[
                {"tool_name": "file_write", "tool_params": {"path": f"/{i}", "content": "x"}}
                for i in range(n)
            ],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is True

    def test_same_total_across_loops_counts(self):
        """跨轮 + 轮内多调用的累计也要计满。"""
        from crescent.execution.agent_parts.loop_guard import _TOOL_HARD_LIMIT_WRITE

        loops = []
        for i in range(5):
            loops.append(
                AgentLoop(
                    loop_index=i,
                    executes=[
                        {
                            "tool_name": "file_write",
                            "tool_params": {"path": f"/{i}-{j}", "content": "x"},
                        }
                        for j in range(5)
                    ],
                )
            )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = loops
        current = loops[-1]
        # 累计 25 次 > 上限 20；旧口径（每轮只算首条）只有 5 次，不会触发
        assert TaskAgent._tool_overuse_hard_limit(task, current) is True
        assert _TOOL_HARD_LIMIT_WRITE == 20

    def test_below_limit_not_triggered(self):
        loop = AgentLoop(
            loop_index=0,
            executes=[{"tool_name": "file_write", "tool_params": {"path": "/a", "content": "x"}} for _ in range(3)],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is False

    def test_should_continue_with_only_executes(self):
        """只有 executes 没有 execute 时，不应被判为「无工具调用」。"""
        agent, _ = _make_agent()
        loop = AgentLoop(
            loop_index=0,
            executes=[{"tool_name": "file_read", "tool_params": {}}],
        )
        loop.execute = {}
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert agent._should_continue(task, loop, 30) is True

    def test_should_continue_stops_without_any_call(self):
        """本轮没有任何工具调用 → 停止循环。"""
        agent, _ = _make_agent()
        loop = AgentLoop(loop_index=0)
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert agent._should_continue(task, loop, 30) is False


class TestGuardReadWriteDifferentiation:
    """读写差异化口径（doc 09 C2/C4/D3/D5）。

    - 读类（file_read / file_grep / 只读命令）幂等，不设上限；
    - 写类保留计数刹车（阈值 20），失败执行仍计数；
    - 被裁槽位（culled_by_planner）从未执行，不计入任何一侧（C2 修复）。
    """

    def test_read_unlimited(self):
        """file_read 超量不触发（C4 修复：合法批量读不得被硬上限误杀）。"""
        loop = AgentLoop(
            loop_index=0,
            executes=[
                {"tool_name": "file_read", "tool_params": {"path": f"/{i}"}}
                for i in range(30)
            ],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is False

    def test_command_readonly_unlimited(self):
        """只读命令（git log）超量不触发。"""
        loop = AgentLoop(
            loop_index=0,
            executes=[
                {"tool_name": "command_executor", "tool_params": {"command": "git log --oneline"}}
                for _ in range(21)
            ],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is False

    def test_command_write_triggers(self):
        """写命令（改变系统状态）计入写类，超量触发。"""
        loop = AgentLoop(
            loop_index=0,
            executes=[
                {"tool_name": "command_executor", "tool_params": {"command": f"rm -rf dir{i}"}}
                for i in range(21)
            ],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is True

    def test_culled_slots_not_counted(self):
        """被裁槽位不计入写类额度（C2 修复回归锁）。

        18 次真实执行 + 5 次被裁：修复前按原始槽位计 23 > 20 会误触发。
        """
        execs = [
            {"tool_name": "file_write", "tool_params": {"path": f"/{i}", "content": "x"}}
            for i in range(18)
        ]
        execs += [
            {
                "tool_name": "file_write",
                "tool_params": {"path": "/culled", "content": "x"},
                "success": False,
                "error": "culled_by_planner",
            }
            for _ in range(5)
        ]
        loop = AgentLoop(loop_index=0, executes=execs)
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is False

    def test_culled_only_current_loop(self):
        """历史已超限但当前轮该工具仅被裁（未真实执行）→ 不触发。"""
        loops = []
        for i in range(5):
            loops.append(
                AgentLoop(
                    loop_index=i,
                    executes=[
                        {
                            "tool_name": "file_write",
                            "tool_params": {"path": f"/{i}-{j}", "content": "x"},
                        }
                        for j in range(5)
                    ],
                )
            )
        culled = AgentLoop(
            loop_index=5,
            executes=[
                {
                    "tool_name": "file_write",
                    "tool_params": {"path": "/culled", "content": "x"},
                    "success": False,
                    "error": "culled_by_planner",
                }
            ],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = loops + [culled]
        # 历史 25 次已超 20，但当前轮只有被裁槽位——避免「旧账 + 本轮纯被裁」误杀
        assert TaskAgent._tool_overuse_hard_limit(task, culled) is False

    def test_failed_read_not_counted(self):
        """读类失败不计数（读类整体豁免）。"""
        loop = AgentLoop(
            loop_index=0,
            executes=[
                {
                    "tool_name": "file_read",
                    "tool_params": {"path": f"/{i}"},
                    "success": False,
                    "error": "not found",
                }
                for i in range(21)
            ],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is False

    def test_failed_write_still_counted(self):
        """写类失败执行仍计数（真实消耗了资源）。"""
        loop = AgentLoop(
            loop_index=0,
            executes=[
                {
                    "tool_name": "file_write",
                    "tool_params": {"path": f"/{i}", "content": "x"},
                    "success": False,
                    "error": "permission denied",
                }
                for i in range(21)
            ],
        )
        task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
        task.agent_loops = [loop]
        assert TaskAgent._tool_overuse_hard_limit(task, loop) is True


# ═══════════════════════════════════════════════════════════════════════════════
# 循环守卫 v2：跨轮零增益判定
# ═══════════════════════════════════════════════════════════════════════════════


def _mk_exec(
    tool: str,
    params: dict,
    result: str = "ok",
    success: bool = True,
    error: str = "",
    stop_signal: str = "",
) -> dict:
    """构造一条执行槽位。"""
    slot = {
        "tool_name": tool,
        "tool_params": dict(params),
        "tool_result": result,
        "success": success,
        "error": error,
    }
    if stop_signal:
        slot["stop_signal"] = stop_signal
    return slot


def _run_guard(rounds: list[list[dict]]) -> list[AgentLoop]:
    """按真实执行顺序跑守卫：每轮先 append 到 agent_loops 再判定（与 execute_stream 一致）。"""
    agent, _ = _make_agent()
    task = Task(task_id="t1", user_id="u1", session_id="s1", workspace_id="ws1")
    task.agent_loops = []
    loops = []
    for i, execs in enumerate(rounds):
        loop = AgentLoop(loop_index=i, executes=[dict(e) for e in execs])
        loop.execute = loop.executes[0] if loop.executes else {}
        task.agent_loops.append(loop)
        agent._should_continue(task, loop, 30)
        loops.append(loop)
    return loops


class TestLoopGuardV2:
    """跨轮零增益判定的回归锁（基线：2026-09-17 误报，日志 session 35d88408）。"""

    def test_parallel_reads_of_different_files_not_stuck(self):
        """35d88408 复刻：前轮读过文件 + 本轮并行读 3 个不同文件 → 不触发。"""
        rounds = [
            [
                _mk_exec("file_read", {"path": "/repo/src/__init__.py"}, "init 内容"),
                _mk_exec("file_read", {"path": "/repo/src/__main__.py"}, "main 内容"),
            ],
            [_mk_exec("command_executor", {"command": "git log --oneline"}, "git 输出")],
            [_mk_exec("file_grep", {"path": "/repo", "pattern": "*.toml"}, "找到 1 个")],
            [
                _mk_exec("file_read", {"path": "/repo/pyproject.toml"}, "pyproject 内容"),
                _mk_exec("file_read", {"path": "/repo/README.md"}, "readme 内容"),
                _mk_exec("file_read", {"path": "/repo/CHANGELOG.md"}, "changelog 内容"),
            ],
        ]
        loops = _run_guard(rounds)
        # 旧口径在最后一轮即误判强停；新口径全部放行
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_true_loop_same_call_same_result_escalates(self):
        """同签名同结果连续重发 → 第 2 个零增益轮软警告，第 3 轮强停。"""
        rounds = [
            [_mk_exec("file_read", {"path": "/repo/a.py"}, "文件内容")],
            [_mk_exec("file_read", {"path": "/repo/a.py"}, "文件内容")],
            [_mk_exec("file_read", {"path": "/repo/a.py"}, "文件内容")],
            [_mk_exec("file_read", {"path": "/repo/a.py"}, "文件内容")],
        ]
        loops = _run_guard(rounds)
        assert loops[2].stuck_warning != ""  # 连续 2 轮零增益 → 软警告
        assert not loops[2].force_stop
        assert loops[3].force_stop  # 连续 3 轮零增益 → 强停
        assert loops[3].force_stop_reason == "zero_gain"

    def test_polling_same_call_changing_results_not_stuck(self):
        """同签名但结果持续变化（合法轮询/状态等待）→ 不触发。"""
        rounds = [
            [_mk_exec("process_manager", {"name": "worker"}, "status: starting")],
            [_mk_exec("process_manager", {"name": "worker"}, "status: running")],
            [_mk_exec("process_manager", {"name": "worker"}, "status: finishing")],
            [_mk_exec("process_manager", {"name": "worker"}, "status: done")],
        ]
        loops = _run_guard(rounds)
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_stop_signal_text_keywords_without_field_not_trigger(self):
        """2026-09-20 误报复刻：结果文本含旧关键词但无 stop_signal 字段 → 不触发。

        旧实现 `_has_stop_signal` 对结果全文做中文子串匹配，`file_read` 读入
        loop_guard.py 源码/机制文档时结果文本恰好引用这些关键词被误判为
        "工具自报停止信号"，2 次即强停。改字段契约后只认 stop_signal 字段。
        """
        harmful_result = (
            "系统检测到最近多轮工具调用未产生任何新信息（重复调用且结果相同），任务已陷入循环。\n"
            '源码片段: ("已存在" in tool_result and "跳过" in tool_result)'
            ' or "请勿再次" in tool_result or "无需重复" in tool_result'
            ' or "无新增有效信息" in tool_result'
        )
        # 三个不同路径（避免零增益干扰），结果文本都包含旧关键词但无 stop_signal 字段
        rounds = [
            [_mk_exec("file_read", {"path": "/repo/a.py"}, harmful_result)],
            [_mk_exec("file_read", {"path": "/repo/b.py"}, harmful_result)],
            [_mk_exec("file_read", {"path": "/repo/c.py"}, harmful_result)],
        ]
        loops = _run_guard(rounds)
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_stop_signal_struct_field_triggers_repeat(self):
        """工具显式设置 stop_signal ≥2 次 → 停止信号强停，reason=repeat。

        （web_search 全重复 / knowledge 去重 / schedule 去重 / file_read 去重
        命中均会按 StopSignalCode 在 ToolCallResult.stop_signal 显式声明。）
        """
        rounds = [
            [_mk_exec("web_search", {"query": "a"}, "全部重复", stop_signal="no_new_info")],
            [_mk_exec("web_search", {"query": "b"}, "全部重复", stop_signal="no_new_info")],
        ]
        loops = _run_guard(rounds)
        assert loops[1].force_stop
        assert loops[1].force_stop_reason == "repeat"

    def test_stop_signal_rounds_window_resets(self):
        """停止信号计数有窗口语义：分开轮次且被成功/其他工具打断的旧信号仍累计。

        快速路径的语义是"最近 _STOP_SIGNAL_ROUNDS 轮内 ≥2 次显式信号"，跨轮
        累计（与失败风暴一致），不因轮次间隔而清零。
        """
        rounds = [
            [_mk_exec("web_search", {"query": "a"}, "重复", stop_signal="no_new_info")],
            [_mk_exec("file_read", {"path": "/repo/x.py"}, "新信息")],
            [_mk_exec("web_search", {"query": "b"}, "重复", stop_signal="no_new_info")],
        ]
        loops = _run_guard(rounds)
        assert loops[2].force_stop
        assert loops[2].force_stop_reason == "repeat"

    def test_reread_after_edit_has_gain(self):
        """file_edit 后回读同一文件验证：结果已变化 → 有增益，不触发。"""
        rounds = [
            [_mk_exec("file_read", {"path": "/repo/a.py"}, "旧内容")],
            [_mk_exec("file_edit", {"path": "/repo/a.py", "old": "x", "new": "y"}, "已修改")],
            [_mk_exec("file_read", {"path": "/repo/a.py"}, "新内容")],
        ]
        loops = _run_guard(rounds)
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_culled_calls_excluded_from_repeat_and_failure(self):
        """被裁剪调用重发（error=culled_by_planner）是设计内重试，不计入重复与失败。"""
        rounds = [
            [
                _mk_exec("command_executor", {"command": "git log"}, "git 输出"),
                _mk_exec(
                    "file_list", {"path": "/repo/src"}, "裁剪占位",
                    success=False, error="culled_by_planner",
                ),
                _mk_exec(
                    "file_grep", {"path": "/repo", "pattern": "*.md"}, "裁剪占位",
                    success=False, error="culled_by_planner",
                ),
            ],
            [
                # 下一轮原样重发被裁的 2 个只读调用
                _mk_exec("file_list", {"path": "/repo/src"}, "目录列表"),
                _mk_exec("file_grep", {"path": "/repo", "pattern": "*.md"}, "找到 2 个"),
            ],
        ]
        loops = _run_guard(rounds)
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_failure_storm_stops_with_failure_reason(self):
        """连续 4 次执行失败 → 强停且定性为 failure（优先于零增益定性）。"""
        rounds = [
            [_mk_exec("web_fetch", {"url": "https://x"}, "连接超时", success=False, error="timeout")]
            for _ in range(4)
        ]
        loops = _run_guard(rounds)
        assert loops[3].force_stop
        assert loops[3].force_stop_reason == "failure"

    def test_alternating_loop_caught(self):
        """A,B,A,B 交替且结果相同 → 零增益升级捕获（旧口径只看本轮最后一条会漏）。"""
        a = _mk_exec("file_read", {"path": "/repo/a.py"}, "A 内容")
        b = _mk_exec("file_grep", {"path": "/repo", "pattern": "foo"}, "匹配 0 行")
        rounds = [[a], [b], [a], [b], [a]]
        loops = _run_guard(rounds)
        assert loops[3].stuck_warning != ""
        assert loops[4].force_stop
        assert loops[4].force_stop_reason == "zero_gain"

    def test_overuse_sets_reason(self):
        """单轮塞 21 个写类调用 → 硬上限触发，reason=overuse（R5 行为保留）。"""
        rounds = [
            [
                _mk_exec("file_write", {"path": f"/repo/f{i}.py", "content": "x"})
                for i in range(21)
            ]
        ]
        loops = _run_guard(rounds)
        assert loops[0].force_stop
        assert loops[0].force_stop_reason == "overuse"

    def test_params_equivalent_structural_keys_exact(self):
        """结构性键精确比较：同仓库不同文件不再判「相似」（旧误报根因）。"""
        assert (
            TaskAgent._params_equivalent(
                {"path": "/repo/README.md"}, {"path": "/repo/CHANGELOG.md"}
            )
            is False
        )
        assert (
            TaskAgent._params_equivalent(
                {"path": "/repo/README.md"}, {"path": "/repo/README.md"}
            )
            is True
        )
        # 自由文本键保留模糊匹配（词序重排仍算等价）
        assert (
            TaskAgent._params_equivalent(
                {"query": "查询北京天气"}, {"query": "北京天气查询"}
            )
            is True
        )


class TestWriteRegression:
    """M2c 写回归检测（doc 09）：病态写循环的定义是状态不收敛而非次数。

    - 震荡：file_write 内容 hash 回退到该路径历史值（A→B→A）；
    - 无效写：写入与上次相同的内容（no-op）；
    - 编辑反转：file_edit (old→new) 恰好撤销历史编辑 (new→old)；
    - 合法多编辑（同文件多次不同修改、内容单调演进）零误伤。
    """

    def test_write_oscillation_warns_then_stops(self):
        """A→B→A→B→A 震荡：第 1 个回归事件软警告，累计 3 个事件强停。"""
        a = _mk_exec("file_write", {"path": "/repo/a.py", "content": "version A content alpha"})
        b = _mk_exec("file_write", {"path": "/repo/a.py", "content": "version B content beta"})
        rounds = [[a], [b], [a], [b], [a]]
        loops = _run_guard(rounds)
        # 事件序列：第 3 次写(A) event1 → 警告；第 4 次写(B) event2；
        # 第 5 次写(A) event3 → 强停
        assert loops[2].stuck_warning != ""
        assert not loops[2].force_stop
        assert loops[4].force_stop
        assert loops[4].force_stop_reason == "write_regression"

    def test_noop_write_counts(self):
        """连续写入相同内容 = 无效写，逐次累计回归事件。"""
        w = _mk_exec("file_write", {"path": "/repo/a.py", "content": "same content"})
        rounds = [[w], [w], [w]]
        loops = _run_guard(rounds)
        # 第 2 次写 event1（警告）、第 3 次写 event2——未达强停阈值，
        # 但零增益会先接住（同参数同结果）；此处只验证回归事件已累计
        assert loops[1].stuck_warning != ""
        assert not loops[1].force_stop
        assert not loops[2].force_stop

    def test_edit_reversal_detected(self):
        """file_edit 反转（x→y 后又 y→x）是回归事件，累计触发。"""
        fwd = _mk_exec("file_edit", {"path": "/repo/a.py", "old_str": "x", "new_str": "y"})
        rev = _mk_exec("file_edit", {"path": "/repo/a.py", "old_str": "y", "new_str": "x"})
        rounds = [[fwd], [rev], [fwd], [rev]]
        loops = _run_guard(rounds)
        # 事件：第 2 轮反转 event1（警告）、第 3 轮 event2、第 4 轮 event3 → 强停
        assert loops[1].stuck_warning != ""
        assert loops[3].force_stop
        assert loops[3].force_stop_reason == "write_regression"

    def test_legit_multiedit_same_file_not_flagged(self):
        """同文件多次不同编辑（用户场景：一个 Python 文件改多处）零误伤。"""
        rounds = [
            [_mk_exec("file_edit", {"path": "/repo/a.py", "old_str": f"old{i}", "new_str": f"new{i}"})]
            for i in range(12)
        ]
        loops = _run_guard(rounds)
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_legit_monotonic_writes_not_flagged(self):
        """同文件内容单调演进（每次写入都不同）零误伤。

        注意内容需语义上真正不同：零增益的模糊键（token overlap ≥ 0.6）
        会把「仅序号递增的相似内容」判为等价调用——那是零增益的既有口径，
        不是写回归的误伤。
        """
        contents = [
            "配置数据库连接串 postgres://localhost/app",
            "添加网络重试逻辑与指数退避",
            "重构解析器为显式状态机",
            "补充边界条件的单元测试",
            "更新安装文档与环境变量说明",
            "修复时区偏移的计算误差",
        ]
        rounds = [
            [_mk_exec("file_write", {"path": "/repo/a.py", "content": c})]
            for c in contents
        ]
        loops = _run_guard(rounds)
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_different_paths_never_interfere(self):
        """不同路径之间互不影响：各路径独立建 hash 历史。

        注意内容需语义上真正不同——同参数同结果的 A,B,A,B 交替是零增益
        判定的既有职责（见 test_alternating_loop_caught），不属于写回归。
        """
        rounds = [
            [_mk_exec("file_write", {"path": "/repo/a.py", "content": "数据库连接配置"})],
            [_mk_exec("file_write", {"path": "/repo/b.py", "content": "日志格式化工具"})],
            [_mk_exec("file_write", {"path": "/repo/a.py", "content": "缓存淘汰策略"})],
            [_mk_exec("file_write", {"path": "/repo/b.py", "content": "命令行入口"})],
        ]
        loops = _run_guard(rounds)
        # a.py 与 b.py 各自路径内无内容回退，不触发
        assert all(not lp.force_stop for lp in loops)
        assert all(lp.stuck_warning == "" for lp in loops)

    def test_missing_params_skipped(self):
        """参数缺失/非字符串的槽位跳过，不误判。"""
        rounds = [
            [_mk_exec("file_write", {"path": "/repo/a.py"})],  # 无 content
            [_mk_exec("file_write", {"content": "x"})],  # 无 path
            [_mk_exec("file_edit", {"path": "/repo/a.py", "old_str": "x", "new_str": "x"})],  # 无效编辑
        ]
        loops = _run_guard(rounds)
        # 仅第 3 轮 old==new 计 1 个事件 → 警告，不强停
        assert loops[2].stuck_warning != ""
        assert all(not lp.force_stop for lp in loops)


# ═══════════════════════════════════════════════════════════════════════════════
# 上下文回灌
# ═══════════════════════════════════════════════════════════════════════════════


class TestContextReplay:
    """验证清单 7 / 8：消息形态与 token 估算。"""

    @staticmethod
    def _manager(tool_result_max_chars: int = 2000):
        from crescent.capability.context.context_manager import ContextManager

        cm = ContextManager.__new__(ContextManager)
        cm._config = SimpleNamespace(tool_result_max_chars=tool_result_max_chars)
        return cm

    @staticmethod
    def _loop(n: int = 3) -> AgentLoop:
        return AgentLoop(
            loop_index=1,
            thinking={"thinking": "计划", "result": ""},
            summary="读取文档",
            executes=[
                {
                    "tool_name": "file_read",
                    "tool_params": {"path": f"/{i}.md"},
                    "tool_result": f"[工具调用] file_read\n[执行成功] 内容{i}" * 50,
                    "success": True,
                }
                for i in range(n)
            ],
        )

    def test_one_assistant_one_user_with_numbering(self):
        """一个 loop → 1 条 assistant（N 个调用块）+ 1 条 user（N 段编号结果）。

        必须合并成一条 user：上下文要求 user/assistant 严格交替。
        """
        cm = self._manager()
        msgs = cm._build_detail_loop_messages([self._loop(3)], dialect=TextDialect())

        assert len(msgs) == 2
        assistant, user = msgs
        assert assistant.role == "assistant"
        assert user.role == "user"
        # assistant 里 3 个工具调用块
        assert assistant.content.count("[[TOOL file_read]]") == 3
        # user 一条消息容纳全部结果，按 #k/N 编号
        for k in (1, 2, 3):
            assert "#1/3" in user.content
            assert f"#{k}/3" in user.content

    def test_single_call_has_no_numbering(self):
        """单调用时保持原有格式（不加编号），避免改动既有 few-shot 形态。"""
        cm = self._manager()
        msgs = cm._build_detail_loop_messages([self._loop(1)], dialect=TextDialect())
        assert "#1/1" not in msgs[1].content
        assert msgs[1].content.startswith("[工具结果 [Loop 1]]")

    def test_budget_is_shared_across_calls(self):
        """多调用时预算按条均摊（R4），不得每条都吃满。"""
        cm = self._manager(tool_result_max_chars=2000)
        msgs = cm._build_detail_loop_messages([self._loop(4)], dialect=TextDialect())
        # 4 条 → 每条约 500 字符，总量受控在单条预算量级
        assert len(msgs[1].content) < 2000 * 4

    def test_estimate_tokens_counts_all_execs(self):
        """token 估算必须累加全部执行，否则压缩触发过晚。"""
        from crescent.capability.context.context_manager import ContextManager

        loop = self._loop(3)
        total = ContextManager._estimate_loop_tokens(loop)
        single = ContextManager._estimate_loop_tokens(
            AgentLoop(loop_index=1, executes=[loop.executes[0]])
        )
        # 3 条内容的估算必须显著大于只算首条
        assert total > single * 2

    def test_legacy_dict_format(self):
        """dict 形态（无 executes 键）仍然可用。"""
        cm = self._manager()
        msgs = cm._build_detail_loop_messages(
            [{"loop_index": 1, "thinking_text": "想", "tool_name": "file_read",
              "tool_params": {"path": "/a"}, "tool_result": "内容"}],
            dialect=TextDialect(),
        )
        assert len(msgs) == 2
        assert "file_read" in msgs[0].content


# ═══════════════════════════════════════════════════════════════════════════════
# 协议提示词
# ═══════════════════════════════════════════════════════════════════════════════


class TestInstructionMentionsMultiCall:
    """验证清单：提示词必须教会模型「互不依赖时一次输出多个」。"""

    def test_instruction_contains_multi_call_rule(self):
        text = TextDialect().render_instruction("continue")
        assert "互不依赖" in text
        assert "#1/N" in text
        assert text.count("[[TOOL ") >= 3  # 单调用示范 1 个 + 多调用示范 2 个

    def test_instruction_first_mode_also_mentions(self):
        assert "互不依赖" in TextDialect().render_instruction("first")


class TestInstructionDeclaresMaxToolsPerLoop:
    """验证清单：提示词必须声明单轮调用上限（模型不知道就会列十几个被裁）。"""

    def _dialects(self):
        from crescent.core.tool_dialects import DialectRegistry

        registry = DialectRegistry.get()
        return [registry.get_dialect(name) for name in ("text", "xml", "native")]

    def test_all_dialects_state_the_cap(self):
        from crescent.models.task import MAX_TOOLS_PER_LOOP

        expected = f"最多输出 {MAX_TOOLS_PER_LOOP} 个工具调用"
        for dialect in self._dialects():
            for mode in ("first", "continue"):
                assert expected in dialect.render_instruction(mode), (
                    f"{type(dialect).__name__}/{mode} 未声明单轮上限"
                )

    def test_cap_is_shared_with_enforcement(self):
        """提示词数字与执行侧截断常量同源（定义点在 models.task）。"""
        from crescent.core.tool_dialects.base import MAX_TOOLS_PER_LOOP as dialect_const
        from crescent.execution.agent_parts.response_parser import (
            MAX_TOOLS_PER_LOOP as parser_const,
        )
        from crescent.models.task import MAX_TOOLS_PER_LOOP as model_const

        assert model_const == parser_const == dialect_const
        assert model_const >= 1
