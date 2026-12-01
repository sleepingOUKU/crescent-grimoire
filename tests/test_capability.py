"""上下文组装测试：游标驱动加载 + 前序任务轮次渲染。"""

from unittest.mock import AsyncMock, MagicMock

from crescent.capability.context.context_manager import ContextManager
from crescent.models.task import AgentLoop


def _task_result(i: int) -> dict:
    """构造第 i 个任务的 task_result 记录（会话历史的骨架行）。"""
    return {
        "role": "assistant",
        "type": "task_result",
        "task_id": f"task_{i}",
        "workspace_id": "w1",
        "description": f"任务{i}",
        "result": f"结果{i}",
    }


def _user_row(i: int) -> dict:
    """构造第 i 个任务的 User 行（游标锚点；任务创建前即落盘）。"""
    return {
        "role": "user",
        "content": f"任务{i}",
        "task_id": f"task_{i}",
        "workspace_id": "w1",
    }


def _task_pair(i: int) -> list[dict]:
    """User(T) → Result(T) 两行，构成一个已终结任务的单元流。"""
    return [_user_row(i), _task_result(i)]


def _make_context_manager(
    messages: list[dict],
    state: dict | None = None,
) -> ContextManager:
    """构造仅带存储桩的 ContextManager，用于会话上下文加载测试。

    新加载路径是「游标 → 文件尾」，依赖三个存储接口：
      - read_session_context_state：游标 + 执行概况（context_state.json）
      - get_messages_from_indexed：带物理行号的消息读取
      - get_session_message_count：冷启动兜底读取
    """
    storage = MagicMock()
    storage.read_session_context_state = AsyncMock(return_value=state or {})
    storage.read_fold_records = AsyncMock(return_value=(state or {}).get("fold_records") or [])
    storage.get_session_message_count = AsyncMock(return_value=len(messages))
    storage.get_messages_from_indexed = AsyncMock(
        side_effect=lambda sid, start: [(i, m) for i, m in enumerate(messages) if i >= start]
    )
    storage.get_task_with_loops = AsyncMock(return_value=None)
    return ContextManager(storage_manager=storage, memory_store=MagicMock())


def _fake_task_with_loops(n_loops: int = 1, start_index: int = 1, final_result: bool = False):
    """构造带 agent_loops 的任务桩（使用真实 AgentLoop，保证映射字段完整）。

    final_result=True 时最后一轮为结果输出轮（无工具调用），
    否则每轮均为工具调用轮。
    """
    tw = MagicMock()
    loops = []
    for i in range(n_loops):
        is_last_result = final_result and i == n_loops - 1
        loops.append(
            AgentLoop(
                loop_id=f"loop_{start_index + i}",
                loop_index=start_index + i,
                thinking={
                    "thinking": f"思考{start_index + i}",
                    "result": "最终答案" if is_last_result else "",
                },
                execute=(
                    {}
                    if is_last_result
                    else {
                        "tool_name": "web_search",
                        "tool_params": {"q": "x"},
                        "tool_result": "搜索结果",
                        "success": True,
                    }
                ),
            )
        )
    tw.agent_loops = loops
    return tw


class TestLoadSessionContext:
    """_load_session_context 游标驱动加载。

    会话历史被建模为单元流 User(T) → Loop(T,≥0) → Result(T)：User 行给出任务
    顺序与游标锚点（anchor_line），task_result 行给出结论/描述/时间；每个前序
    任务产出一个轮次 {task_id, description, result, created_at, msg_line,
    anchor_line, loops}。
    """

    async def test_task_result_builds_turn(self):
        """User + task_result 构成前序轮次；task_submitted 占位不产生轮次。"""
        messages = [
            {"role": "user", "content": "微信测试", "task_id": "task_1"},
            {
                "role": "assistant",
                "type": "task_submitted",
                "content": "任务已提交，开始执行",
                "task_id": "task_1",
            },
            {
                "role": "assistant",
                "type": "task_result",
                "task_id": "task_1",
                "description": "微信测试",
                "result": "收到！一切正常",
            },
        ]
        cm = _make_context_manager(messages)

        ctx = await cm._load_session_context("session_1", "task_2")

        turns = ctx["prev_task_turns"]
        assert len(turns) == 1
        assert turns[0]["task_id"] == "task_1"
        assert turns[0]["description"] == "微信测试"
        assert turns[0]["result"] == "收到！一切正常"
        assert turns[0]["msg_line"] == 2  # task_result 行号，供时间线核对
        assert turns[0]["anchor_line"] == 0  # User 行号 = 游标锚点

    async def test_current_task_excluded(self):
        """当前任务不进前序轮次，但其 User 锚点与 loop 起点单独带出。"""
        messages = _task_pair(1) + _task_pair(2)
        cm = _make_context_manager(messages)

        ctx = await cm._load_session_context("session_1", "task_2")

        assert [t["task_id"] for t in ctx["prev_task_turns"]] == ["task_1"]
        assert ctx["current_anchor_line"] == 2  # task_2 的 User 行
        assert ctx["current_loop_start"] == 0

    async def test_all_loaded_tasks_carry_loops(self):
        """游标起的每个任务都携带完整 loops（不再有「最近 3 个才有 loops」的分级）。"""
        messages = [m for i in range(5) for m in _task_pair(i)]
        cm = _make_context_manager(messages)
        cm._storage.get_task_with_loops = AsyncMock(
            side_effect=lambda tid, ws: _fake_task_with_loops()
        )

        ctx = await cm._load_session_context("session_1", "task_x")

        turns = ctx["prev_task_turns"]
        assert len(turns) == 5
        assert [t["task_id"] for t in turns if t["loops"]] == [f"task_{i}" for i in range(5)]

    async def test_no_fixed_task_window(self):
        """取消「最多保留最近 6 个任务」硬窗口：冷启动装载全部任务。"""
        messages = [m for i in range(9) for m in _task_pair(i)]
        cm = _make_context_manager(messages)

        ctx = await cm._load_session_context("session_1", "task_x")

        turns = ctx["prev_task_turns"]
        assert len(turns) == 9
        assert turns[0]["task_id"] == "task_0"

    async def test_cold_start_reads_from_stream_start(self):
        """冷启动（无游标）从会话流起点全量装载，行号保持真实物理位置。"""
        messages = [m for i in range(80) for m in _task_pair(i)]
        cm = _make_context_manager(messages)

        ctx = await cm._load_session_context("session_1", "task_x")

        cm._storage.get_messages_from_indexed.assert_called_once_with("session_1", 0)
        turns = ctx["prev_task_turns"]
        assert turns[0]["anchor_line"] == 0
        assert turns[0]["msg_line"] == 1
        assert turns[0]["task_id"] == "task_0"

    async def test_fold_records_come_from_independent_file(self):
        """折叠记录来自独立文件（fold_records/ 目录），不再读 context_state 的概况字段。"""
        messages = _task_pair(1)
        state = {
            "cursor": {},
            "fold_records": [
                {
                    "id": 1,
                    "coverage": {"from": {"task_id": "task_0", "loop_index": 1},
                                 "to": {"task_id": "task_0", "loop_index": 3}},
                    "text": "历史正文",
                }
            ],
        }
        cm = _make_context_manager(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_x")

        assert [r["text"] for r in ctx["fold_records"]] == ["历史正文"]
        assert ctx["cursor"] == {}

    async def test_cursor_fast_path_reads_from_user_anchor(self):
        """游标有效时从 User 锚点行起读取，锚点任务自身完整注入。"""
        messages = [m for i in range(4) for m in _task_pair(i)]
        state = {
            "cursor": {"task_id": "task_2", "loop_index": 0, "anchor_line": 4},
            "overview": "概况",
        }
        cm = _make_context_manager(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_x")

        cm._storage.get_messages_from_indexed.assert_called_once_with("session_1", 4)
        assert [t["task_id"] for t in ctx["prev_task_turns"]] == ["task_2", "task_3"]
        assert ctx["cursor"]["task_id"] == "task_2"

    async def test_anchor_drift_relocates_by_task_id(self):
        """锚点行号漂移但 task_id 仍在流中 → 按 task_id 反查 User 行重定位。"""
        messages = [m for i in range(4) for m in _task_pair(i)]
        state = {"cursor": {"task_id": "task_2", "loop_index": 0, "anchor_line": 999}}
        cm = _make_context_manager(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_x")

        assert ctx["cursor"]["anchor_line"] == 4  # 就地修正为真实 User 行
        assert [t["task_id"] for t in ctx["prev_task_turns"]] == ["task_2", "task_3"]

    async def test_anchor_task_missing_falls_back_to_cold_start(self):
        """锚任务在流中查不到（被删）→ 冷启动，不丢历史。"""
        messages = [m for i in range(3) for m in _task_pair(i)]
        state = {"cursor": {"task_id": "task_9", "loop_index": 0, "anchor_line": 1}}
        cm = _make_context_manager(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_x")

        assert [t["task_id"] for t in ctx["prev_task_turns"]] == [
            "task_0",
            "task_1",
            "task_2",
        ]
        assert ctx["cursor"] == {}  # 冷启动后游标清空，本次不折叠

    async def test_anchor_line_beyond_eof_relocates(self):
        """游标行号超出文件尾部（会话被归档裁剪）→ 按 task_id 重定位。"""
        messages = _task_pair(0)
        state = {"cursor": {"task_id": "task_0", "loop_index": 0, "anchor_line": 42}}
        cm = _make_context_manager(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_x")

        assert [t["task_id"] for t in ctx["prev_task_turns"]] == ["task_0"]
        assert ctx["cursor"]["anchor_line"] == 0

    async def test_cursor_loop_index_filters_anchor_loops(self):
        """游标带 loop_index 时，锚点任务只注入该轮之后的 loops（其前轮已并入概况）。"""
        messages = _task_pair(1) + _task_pair(2)
        state = {"cursor": {"task_id": "task_1", "loop_index": 3, "anchor_line": 0}}
        cm = _make_context_manager(messages, state=state)
        cm._storage.get_task_with_loops = AsyncMock(
            side_effect=lambda tid, ws: _fake_task_with_loops(n_loops=4, start_index=1)
        )

        ctx = await cm._load_session_context("session_1", "task_x")

        turns = {t["task_id"]: t for t in ctx["prev_task_turns"]}
        assert [lp["loop_index"] for lp in turns["task_1"]["loops"]] == [3, 4]
        # 非锚点任务不受 loop 过滤影响
        assert [lp["loop_index"] for lp in turns["task_2"]["loops"]] == [1, 2, 3, 4]

    async def test_cursor_inside_current_task_sets_loop_start(self):
        """游标落在当前任务内部 → 已折叠前若干轮由 current_loop_start 交给布局层。"""
        messages = _task_pair(1) + [_user_row(2)]
        state = {"cursor": {"task_id": "task_2", "loop_index": 3, "anchor_line": 2}}
        cm = _make_context_manager(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_2")

        assert ctx["current_loop_start"] == 3
        assert ctx["current_anchor_line"] == 2
        # 游标落在当前任务 → 锚点之前的历史已被折叠记录承载，不再重复注入
        assert ctx["prev_task_turns"] == []

    async def test_anchor_task_fully_folded_keeps_user_and_result(self):
        """锚点任务轮次全被折叠 → 仍保留 User 原文与结论（只丢 loops）。"""
        messages = [m for i in (1, 2, 3) for m in _task_pair(i)]
        state = {"cursor": {"task_id": "task_2", "loop_index": 99, "anchor_line": 2}}
        cm = _make_context_manager(messages, state=state)
        cm._storage.get_task_with_loops = AsyncMock(
            side_effect=lambda tid, ws: _fake_task_with_loops(n_loops=4, start_index=1)
        )

        ctx = await cm._load_session_context("session_1", "task_x")

        turns = {t["task_id"]: t for t in ctx["prev_task_turns"]}
        assert list(turns) == ["task_2", "task_3"]
        assert turns["task_2"]["loops"] == []
        assert turns["task_2"]["description"] == "任务2"


class TestTaskIndex:
    """任务索引：只收录已折叠覆盖的已完成任务，装载期派生、不落盘。"""

    @staticmethod
    def _cm(messages: list[dict], state: dict | None = None) -> ContextManager:
        return _make_context_manager(messages, state=state)

    async def test_no_fold_records_means_empty_index(self):
        """无折叠记录 → 索引必为空，不额外读会话流。"""
        messages = [m for i in range(3) for m in _task_pair(i)]
        state = {"cursor": {"task_id": "task_2", "loop_index": 0, "anchor_line": 4}}
        cm = self._cm(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_x")

        assert ctx["task_index"] == []
        cm._storage.get_messages_from_indexed.assert_called_once_with("session_1", 4)

    async def test_index_lists_covered_tasks_only(self):
        """覆盖区间内的已完成任务进索引；保留窗内的任务不进。"""
        messages = [m for i in range(5) for m in _task_pair(i)]
        state = {
            "cursor": {"task_id": "task_3", "loop_index": 0, "anchor_line": 6},
            "fold_records": [
                {
                    "id": 1,
                    "coverage": {
                        "from": {"task_id": "task_0", "loop_index": 0},
                        "to": {"task_id": "task_1", "loop_index": 2},
                    },
                    "text": "记录",
                }
            ],
        }
        cm = self._cm(messages, state=state)

        ctx = await cm._load_session_context("session_1", "task_x")

        assert [e["task_id"] for e in ctx["task_index"]] == ["task_0", "task_1"]
        assert ctx["task_index"][0]["description"] == "任务0"
        assert ctx["task_index"][1]["result"] == "结果1"

    async def test_partially_folded_boundary_task_is_indexed(self):
        """边界任务只折了前半段 → 同时出现在索引与保留窗（同一 task 两处）。"""
        messages = [m for i in range(3) for m in _task_pair(i)]
        state = {
            "cursor": {"task_id": "task_1", "loop_index": 2, "anchor_line": 2},
            "fold_records": [
                {
                    "id": 1,
                    "coverage": {
                        "from": {"task_id": "task_0", "loop_index": 0},
                        "to": {"task_id": "task_1", "loop_index": 1},
                    },
                    "text": "记录",
                }
            ],
        }
        cm = self._cm(messages, state=state)
        cm._storage.get_task_with_loops = AsyncMock(
            side_effect=lambda tid, ws: _fake_task_with_loops(n_loops=4, start_index=1)
        )

        ctx = await cm._load_session_context("session_1", "task_x")

        assert [e["task_id"] for e in ctx["task_index"]] == ["task_0", "task_1"]
        assert [t["task_id"] for t in ctx["prev_task_turns"]] == ["task_1", "task_2"]

    async def test_index_keeps_most_recent_entries(self):
        """条数上限从最旧整条丢弃（取最近的一批）。"""
        messages = [m for i in range(5) for m in _task_pair(i)]
        state = {
            "cursor": {"task_id": "task_4", "loop_index": 0, "anchor_line": 8},
            "fold_records": [
                {
                    "id": 1,
                    "coverage": {
                        "from": {"task_id": "task_0", "loop_index": 0},
                        "to": {"task_id": "task_2", "loop_index": 2},
                    },
                    "text": "记录",
                }
            ],
        }
        cm = self._cm(messages, state=state)
        cm._config.task_index_max_entries = 2

        ctx = await cm._load_session_context("session_1", "task_x")

        assert [e["task_id"] for e in ctx["task_index"]] == ["task_1", "task_2"]

    def test_index_message_is_deterministic_and_truncated(self):
        """索引消息字节稳定；描述/结论按配置截断，换行压平。"""
        cm = ContextManager(storage_manager=MagicMock(), memory_store=MagicMock())
        cm._config.task_index_desc_chars = 8
        cm._config.task_index_result_chars = 8
        entries = [
            {
                "task_id": "t1",
                "description": "查一下\n北京的天气如何",
                "result": "北京晴，气温 25 度",
                "created_at": "2026-10-09T10:00:00",
            }
        ]

        first = cm._build_task_index_message(entries)
        second = cm._build_task_index_message(entries)

        assert first is not None and first.text_content == second.text_content
        assert "## 任务索引" in first.text_content
        assert "2026-10-09 10:00:00" in first.text_content
        assert "查一下 北京" in first.text_content
        assert "北京晴，气温" in first.text_content
        assert cm._build_task_index_message([]) is None


class _TextDialectEngine:
    """引擎桩：把 agent_loop 的解析/渲染方言钉在 text。

    native 自 2026-11-03 起是全局默认（工具走 provider 的 tools 通道，前序
    任务回放形态是 role=tool 的结构化消息）；本类用例校验的是哨兵文本协议
    的回放形态，故显式声明 text。
    """

    @staticmethod
    def get_tool_dialect(purpose: str = "agent_loop"):
        from crescent.core.tool_dialects import DialectRegistry

        return DialectRegistry.get().get_dialect("text")


class TestBuildPrevTaskMessages:
    """前序任务轮次渲染：时序正排、user/assistant 严格交替。"""

    @staticmethod
    def _cm() -> ContextManager:
        cm = ContextManager(storage_manager=MagicMock(), memory_store=MagicMock())
        cm._llm_engine = _TextDialectEngine()
        return cm

    @staticmethod
    def _tool_loop(task_id: str = "t1") -> dict:
        return {
            "loop_index": 1,
            "thinking_text": "思考过程",
            "result": "",
            "tool_name": "web_search",
            "tool_params": {"q": "x"},
            "tool_result": "搜索结果",
            "_task_id": task_id,
        }

    def test_turn_alternation(self):
        """轻量轮次：user 输入 → assistant 最终回复结论（当轮方言渲染）。"""
        cm = self._cm()
        turns = [
            {"task_id": "t1", "description": "任务1", "result": "结论1", "loops": []},
            {"task_id": "t2", "description": "任务2", "result": "结论2", "loops": []},
        ]

        msgs = cm._build_prev_task_messages(turns)

        assert [m.role for m in msgs] == ["user", "assistant", "user", "assistant"]
        # 用户输入统一带【用户消息】前缀（无 created_at 时不带发言时间行）
        assert msgs[0].content == "【用户消息】\n任务1"
        # 收尾结论标 finish=Y：它就是该任务的交付物（_finalize_task 取值链的产物）。
        # 回灌形态必须与实时生成一致——否则历史里全是裸 [[ANSWER]]，模型会以为
        # 自己从不标注 finish，该段前缀缓存也会白白失效。
        assert msgs[1].content == "[[ANSWER finish=Y]]\n结论1\n[[/ANSWER]]"
        assert msgs[2].content == "【用户消息】\n任务2"
        assert msgs[3].content == "[[ANSWER finish=Y]]\n结论2\n[[/ANSWER]]"

    def test_speak_time_rendered_when_created_at(self):
        """带回灌 created_at 时，用户输入附带发言时间（与实时组装字节一致）。"""
        cm = self._cm()
        turns = [
            {
                "task_id": "t1",
                "description": "任务1",
                "result": "结论1",
                "created_at": "2026-09-03T10:20:30.123456",
                "loops": [],
            }
        ]

        msgs = cm._build_prev_task_messages(turns)

        assert msgs[0].content == "【用户消息】\n## 发言时间：2026-09-03 10:20:30\n任务1"

    def test_loops_between_input_and_result(self):
        """带执行过程的轮次：输入 → assistant 工具调用 → user 工具结果 → 结论。"""
        cm = self._cm()
        turns = [
            {
                "task_id": "t1",
                "description": "任务1",
                "result": "结论1",
                "loops": [self._tool_loop()],
            }
        ]

        msgs = cm._build_prev_task_messages(turns)

        assert [m.role for m in msgs] == ["user", "assistant", "user", "assistant"]
        assert "web_search" in msgs[1].content
        assert "[工具结果" in msgs[2].content
        # 同上条：前序任务的收尾结论一律标 finish=Y
        assert msgs[3].content == "[[ANSWER finish=Y]]\n结论1\n[[/ANSWER]]"

    def test_loop_finish_flag_replayed(self):
        """末轮带 result_finish=True 的 loop：回灌保留 finish=Y（与实时形态一致）。"""
        cm = self._cm()
        final_loop = {
            "loop_index": 1,
            "thinking_text": "总结",
            "result": "最终答案",
            "result_finish": True,
            "tool_name": "",
            "tool_params": {},
            "tool_result": "",
            "_task_id": "t1",
        }
        turns = [
            {
                "task_id": "t1",
                "description": "任务1",
                "result": "最终答案",
                "loops": [final_loop],
            }
        ]

        msgs = cm._build_prev_task_messages(turns)

        # 末轮自带 result → 不补收尾结论；该轮的 finish 标注原样透传
        assert (
            sum(
                1
                for m in msgs
                if "[[ANSWER finish=Y]]\n最终答案\n[[/ANSWER]]" in m.content
            )
            == 1
        )

    def test_last_loop_has_result_no_duplicate_close(self):
        """末轮已渲染最终回复段时，轮次收尾不重复注入。"""
        cm = self._cm()
        final_loop = {
            "loop_index": 2,
            "thinking_text": "总结",
            "result": "最终答案",
            "tool_name": "",
            "tool_params": {},
            "tool_result": "",
            "_task_id": "t1",
        }
        turns = [
            {
                "task_id": "t1",
                "description": "任务1",
                "result": "最终答案",
                "loops": [final_loop],
            }
        ]

        msgs = cm._build_prev_task_messages(turns)

        # 裸 [[ANSWER]]：手工 dict 未带 result_finish（真实回灌走 _shape_loop →
        # agent_loop_to_dict，顶层有该字段，会渲染成 [[ANSWER finish=Y]]）。
        # 这里同时覆盖「存量 dict 缺字段 → 按未标注渲染」的兜底。
        assert sum(1 for m in msgs if "[[ANSWER]]\n最终答案\n[[/ANSWER]]" in m.content) == 1

    def test_long_result_truncated(self):
        """收尾结论超长时按配置截断。"""
        cm = self._cm()
        long_result = "长" * 2000
        turns = [{"task_id": "t1", "description": "任务1", "result": long_result, "loops": []}]

        msgs = cm._build_prev_task_messages(turns)

        assert len(msgs[1].content) < len(long_result)
