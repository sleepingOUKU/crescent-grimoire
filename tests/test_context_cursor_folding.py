"""游标 + 折叠记录（FoldRecord）机制测试。

对应 docs/审查与方案/上下文压缩目标形态.md：
  - decide_fold / _next_cursor：一次折叠覆盖全部候选，游标锚在「任务 User 行」
  - _build_plan：尾部 keep_min_loops 个 unit 之前全部可折（含当前任务轮次）
  - _fold_session：先写记录、成功后才推进游标；任一环节失败都**绝不推进游标**
  - shrink_records（S2）：整条淘汰最老记录，最少保留 fold_min_records 条
  - 存储层：fold_records/ 分文件（一条记录一个文件）与 context_state.json 的真实往返；read_from_indexed 行号
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.capability.context.strategies.task import TaskContextStrategy
from crescent.capability.context.context_manager import ContextManager
from crescent.models.context import (
    AssembledContext,
    CompressionConfig,
    ContextPlan,
    ContextUnit,
    FoldRecord,
    StableContext,
)
from crescent.models.task import AgentLoop, Task


def _unit(
    task_id: str,
    loop_index: int = 1,
    tokens: int = 1000,
    msg_line: int = -1,
    is_current: bool = False,
    text: str = "",
    anchor_line: int = -1,
) -> ContextUnit:
    return ContextUnit(
        task_id=task_id,
        loop_index=loop_index,
        is_current_task=is_current,
        tokens=tokens,
        text=text or f"[{task_id} Loop {loop_index}]",
        msg_line=msg_line,
        anchor_line=anchor_line,
    )


def _plan(**kwargs) -> ContextPlan:
    defaults = {
        "session_id": "s1",
        "total_tokens": 10000,
        "trigger_tokens": 8500,
        "target_tokens": 5000,
    }
    defaults.update(kwargs)
    return ContextPlan(**defaults)


def _make_strategy(llm=None, storage=None, config=None) -> TaskContextStrategy:
    return TaskContextStrategy(
        MagicMock(),
        llm or MagicMock(),
        config=config or CompressionConfig(),
        storage_manager=storage,
    )


class TestDecideFold:
    """折叠决策：一次折叠 = 覆盖全部可折叠候选（滞回由保留窗承担）。"""

    def test_returns_all_candidates(self):
        """低于/高于目标线都返回全部候选：是否折叠由触发线把关，折多折少由保留窗决定。"""
        comp = _make_strategy()
        plan = _plan(
            total_tokens=4000,
            target_tokens=5000,
            fold_candidates=[_unit("t1", 1, 1000, msg_line=2)],
        )

        assert [u.task_id for u in comp.decide_fold(plan)] == ["t1"]

    def test_covers_whole_prefix_across_tasks(self):
        """候选跨多个任务时全部纳入同一条记录（coverage 首尾相接、无空洞）。"""
        comp = _make_strategy()
        candidates = [
            _unit("t1", 1, 1000, msg_line=2),
            _unit("t2", 1, 1000, msg_line=5),
            _unit("t3", 1, 1000, msg_line=8),
            _unit("t4", 1, 1000, msg_line=11),
        ]
        plan = _plan(total_tokens=10000, target_tokens=7500, fold_candidates=candidates)

        folded = comp.decide_fold(plan)

        assert [u.task_id for u in folded] == ["t1", "t2", "t3", "t4"]

    def test_does_not_split_by_task(self):
        """任务边界不再限制折叠：同一任务的多轮与多个任务可以同批折叠。"""
        comp = _make_strategy()
        candidates = [
            _unit("t1", 1, 3000, msg_line=2),
            _unit("t1", 2, 3000, msg_line=2),
            _unit("t2", 1, 3000, msg_line=5),
        ]
        plan = _plan(total_tokens=9000, target_tokens=5000, fold_candidates=candidates)

        folded = comp.decide_fold(plan)

        assert [(u.task_id, u.loop_index) for u in folded] == [("t1", 1), ("t1", 2), ("t2", 1)]

    def test_empty_candidates_folds_nothing(self):
        """保留窗吃掉全部候选 → 本次不折叠。"""
        comp = _make_strategy()
        plan = _plan(total_tokens=10000, target_tokens=1000, fold_candidates=[])

        assert comp.decide_fold(plan) == []


class TestNextCursor:
    """新游标 = 第一个未被折叠的单元位置，锚在该任务的 User 行（anchor_line）。"""

    def test_uses_first_kept_unit(self):
        plan = _plan(
            units=[
                _unit("t1", 1, 1000, msg_line=2, anchor_line=0),
                _unit("t2", 1, 1000, msg_line=5, anchor_line=3),
                _unit("t3", 1, 1000, msg_line=8, anchor_line=6),
            ]
        )
        folded = [
            _unit("t1", 1, 1000, msg_line=2, anchor_line=0),
            _unit("t2", 1, 1000, msg_line=5, anchor_line=3),
        ]

        assert TaskContextStrategy._next_cursor(plan, folded) == {
            "task_id": "t3",
            "loop_index": 1,
            "anchor_line": 6,
        }

    def test_anchor_inside_task_uses_loop_index(self):
        """首个保留单元在同一任务的后半段 → 游标带 loop_index，装载时按轮过滤。"""
        kept = _unit("t2", 3, 1000, msg_line=5, anchor_line=3)
        plan = _plan(
            units=[_unit("t2", i, 1000, msg_line=5, anchor_line=3) for i in (1, 2, 3)] + [kept]
        )
        folded = [
            _unit("t2", 1, 1000, msg_line=5, anchor_line=3),
            _unit("t2", 2, 1000, msg_line=5, anchor_line=3),
        ]

        assert TaskContextStrategy._next_cursor(plan, folded) == {
            "task_id": "t2",
            "loop_index": 3,
            "anchor_line": 3,
        }

    def test_kept_current_task_anchors_at_its_user_row(self):
        """保留窗起点落在当前任务内部 → 游标锚当前任务 User 行，装载时切掉前几轮。"""
        current = _unit("t_now", 3, 1000, msg_line=-1, is_current=True, anchor_line=7)
        plan = _plan(
            units=[
                _unit("t1", 1, 1000, msg_line=2, anchor_line=0),
                _unit("t_now", 1, 1000, msg_line=-1, is_current=True, anchor_line=7),
                _unit("t_now", 2, 1000, msg_line=-1, is_current=True, anchor_line=7),
                current,
            ]
        )
        folded = [
            _unit("t1", 1, 1000, msg_line=2, anchor_line=0),
            _unit("t_now", 1, 1000, msg_line=-1, is_current=True, anchor_line=7),
            _unit("t_now", 2, 1000, msg_line=-1, is_current=True, anchor_line=7),
        ]

        assert TaskContextStrategy._next_cursor(plan, folded) == {
            "task_id": "t_now",
            "loop_index": 3,
            "anchor_line": 7,
        }

    def test_falls_back_to_last_folded_when_kept_unit_has_no_anchor(self):
        """保留单元无 User 行可锚（异常数据）→ 游标停在最后被折叠单元之后。"""
        current = _unit("t_now", 1, 1000, msg_line=-1, is_current=True)
        plan = _plan(
            units=[
                _unit("t1", 1, 1000, msg_line=2, anchor_line=0),
                _unit("t2", 1, 1000, msg_line=5, anchor_line=3),
                current,
            ]
        )
        folded = [
            _unit("t1", 1, 1000, msg_line=2, anchor_line=0),
            _unit("t2", 1, 1000, msg_line=5, anchor_line=3),
        ]

        assert TaskContextStrategy._next_cursor(plan, folded) == {
            "task_id": "t2",
            "loop_index": 2,  # 末轮 +1：装载时该任务无剩余轮次，仅作行锚
            "anchor_line": 3,
        }

    def test_no_fold_units_returns_empty(self):
        assert TaskContextStrategy._next_cursor(_plan(units=[]), []) == {}


class TestFoldRecordText:
    """折叠原料与 FoldRecord 构造。"""

    def test_fold_material_keeps_head_and_tail(self):
        """超字符预算时头尾各留一半（最近轮次对下一步最有价值）。"""
        comp = _make_strategy(config=CompressionConfig(fold_input_max_chars=1200))
        units = [_unit("t1", i, tokens=10, text="x" * 500) for i in range(1, 6)]

        material = comp._fold_material(_plan(task_facts={}), units)

        sep = "\n…（中间轮次省略）…\n"
        assert sep in material
        # 头尾各留一半预算（共 1200 字）+ 分隔标记
        assert len(material) == 1200 + len(sep)
        assert material.startswith("x" * 500)  # 头部保留
        assert material.endswith("x" * 500)  # 尾部（最近轮次）保留

    def test_fold_material_prepends_task_input(self):
        """素材带出每个被覆盖任务的用户输入原文（记录不能只剩工具流水）。"""
        comp = _make_strategy()
        plan = _plan(
            task_facts={
                "t1": {"description": "查天气", "result": "北京晴", "msg_line": 2},
            }
        )
        units = [_unit("t1", 1, text="[t1 Loop 1]"), _unit("t1", 2, text="[t1 Loop 2]")]

        material = comp._fold_material(plan, units)

        assert material.startswith("【任务 t1】查天气")
        assert "[t1 Loop 1]" in material and "[t1 Loop 2]" in material
        assert material.count("【任务 t1】") == 1  # 同任务只插一次

    def test_build_record_coverage_spans_first_and_last(self):
        """一次折叠一条记录：coverage = 首末单元区间，可在 task 内部起止。"""
        plan = _plan(fold_records=[])
        units = [_unit("t1", 1), _unit("t2", 1), _unit("t2", 2)]

        record = TaskContextStrategy._build_record(plan, units, "正文")

        assert record.id == 1
        assert record.coverage == {
            "from": {"task_id": "t1", "loop_index": 1},
            "to": {"task_id": "t2", "loop_index": 2},
        }
        assert record.text == "正文"
        assert record.created_at

    def test_build_record_id_increments(self):
        comp = _make_strategy()
        plan = _plan(fold_records=[FoldRecord(id=7, coverage={}, text="旧")])

        assert comp._build_record(plan, [_unit("t1", 1)], "新").id == 8

    def test_append_record_dedupes_same_start(self):
        """游标写失败后重试会重折同一前缀：同起点的旧记录被替换，不产生重复。"""
        comp = _make_strategy()
        old = FoldRecord(
            id=1,
            coverage={"from": {"task_id": "t1", "loop_index": 1}, "to": {"task_id": "t1", "loop_index": 2}},
            text="旧",
        )
        plan = _plan(fold_records=[old])
        new = FoldRecord(
            id=2,
            coverage={"from": {"task_id": "t1", "loop_index": 1}, "to": {"task_id": "t1", "loop_index": 3}},
            text="新",
        )

        records = comp._append_record(plan, new)

        assert [r.text for r in records] == ["新"]

    def test_append_record_fifo_keeps_limit(self):
        """超过 fold_max_records 从最旧整条淘汰，但不少于 fold_min_records。"""
        comp = _make_strategy(config=CompressionConfig(fold_max_records=2, fold_min_records=1))
        existing = [
            FoldRecord(id=i, coverage={"from": {"task_id": f"t{i}", "loop_index": 1}}, text=str(i))
            for i in (1, 2)
        ]
        plan = _plan(fold_records=existing)
        new = FoldRecord(id=3, coverage={"from": {"task_id": "t3", "loop_index": 1}}, text="3")

        records = comp._append_record(plan, new)

        assert [r.id for r in records] == [2, 3]


class TestFoldSessionFlow:
    """_fold_session：折叠只动数据源，失败绝不推进游标。"""

    @staticmethod
    def _context_with_plan(plan: ContextPlan) -> AssembledContext:
        return AssembledContext(
            messages=[], prompt="", token_estimate=plan.total_tokens, plan=plan
        )

    @staticmethod
    def _storage(state=None) -> MagicMock:
        storage = MagicMock()
        state = state or {}
        storage.read_session_context_state = AsyncMock(return_value=state)
        storage.update_session_context_state = AsyncMock(return_value={})
        storage.write_fold_records = AsyncMock(return_value=None)
        storage.read_fold_records = AsyncMock(return_value=state.get("fold_records", []))
        return storage

    @staticmethod
    def _task() -> Task:
        return Task(task_id="t_now", user_id="u1", session_id="s1", workspace_id="ws1",
                    description="当前任务")

    @pytest.mark.asyncio
    async def test_no_storage_degrades_without_fold(self):
        """无存储注入（子 Agent / 早期装配）→ 不折叠，交给 S1/S3/S4。"""
        comp = _make_strategy(llm=MagicMock(chat=AsyncMock(return_value="概况")))
        plan = _plan(fold_candidates=[_unit("t1", 1, 1000, msg_line=2)])

        assert await comp._fold_session(self._context_with_plan(plan), self._task()) is None

    @pytest.mark.asyncio
    async def test_no_plan_returns_none(self):
        comp = _make_strategy(storage=self._storage())

        assert await comp._fold_session(AssembledContext(plan=None), self._task()) is None

    @pytest.mark.asyncio
    async def test_fold_writes_record_and_cursor(self):
        """成功折叠：写一条 FoldRecord + 推进游标，并置 rebuilt_required 要求重建。"""
        llm = MagicMock(chat=AsyncMock(return_value="  记录正文  "))
        storage = self._storage()
        comp = _make_strategy(llm=llm, storage=storage)
        plan = _plan(
            units=[
                _unit("t1", 1, 4000, msg_line=2, anchor_line=0, text="t1 的过程"),
                _unit("t2", 1, 4000, msg_line=5, anchor_line=3, text="t2 的过程"),
                _unit("t_now", 1, 2000, is_current=True, anchor_line=6),
            ],
            fold_candidates=[
                _unit("t1", 1, 4000, msg_line=2, anchor_line=0, text="t1 的过程"),
                _unit("t2", 1, 4000, msg_line=5, anchor_line=3, text="t2 的过程"),
            ],
            task_facts={"t1": {"description": "任务1", "result": "结果1", "msg_line": 2}},
        )
        context = self._context_with_plan(plan)

        result = await comp._fold_session(context, self._task())

        assert result is not None
        assert result.rebuilt_required is True
        assert result.compress_stages == ["s0_fold"]
        # 记录先落盘：一条记录覆盖被折叠的首末单元
        records = storage.write_fold_records.await_args.args[1]
        assert len(records) == 1
        assert records[0]["coverage"] == {
            "from": {"task_id": "t1", "loop_index": 1},
            "to": {"task_id": "t2", "loop_index": 1},
        }
        assert records[0]["text"] == "记录正文"
        assert records[0]["id"] == 1
        # 记录写成功后才推进游标：停在第一个保留单元（当前任务 t_now 的 User 行）
        updates = storage.update_session_context_state.await_args.args[1]
        assert updates["cursor"] == {"task_id": "t_now", "loop_index": 1, "anchor_line": 6}
        assert updates["last_estimate_tokens"] == plan.total_tokens
        # LLM 输入：被折叠过程原文（不再有「旧概况」左半输入）
        prompt = llm.chat.await_args.args[0][0].content
        assert "t1 的过程" in prompt and "t2 的过程" in prompt
        assert llm.chat.await_args.kwargs["purpose"] == "compression"

    @pytest.mark.asyncio
    async def test_llm_failure_does_not_move_cursor(self):
        """概况生成失败 → 不写游标、不置重建标记（否则历史既丢又无概况）。"""
        comp = _make_strategy(
            llm=MagicMock(chat=AsyncMock(return_value="")), storage=self._storage()
        )
        plan = _plan(
            units=[_unit("t1", 1, 9000, msg_line=2)],
            fold_candidates=[_unit("t1", 1, 9000, msg_line=2)],
        )
        context = self._context_with_plan(plan)

        assert await comp._fold_session(context, self._task()) is None
        assert context.rebuilt_required is False

    @pytest.mark.asyncio
    async def test_llm_exception_does_not_move_cursor(self):
        comp = _make_strategy(
            llm=MagicMock(chat=AsyncMock(side_effect=RuntimeError("engine down"))),
            storage=self._storage(),
        )
        plan = _plan(
            units=[_unit("t1", 1, 9000, msg_line=2)],
            fold_candidates=[_unit("t1", 1, 9000, msg_line=2)],
        )

        assert await comp._fold_session(self._context_with_plan(plan), self._task()) is None

    @pytest.mark.asyncio
    async def test_record_write_failure_aborts_fold(self):
        """记录落盘异常 → 本次不折叠，游标绝不推进。"""
        storage = self._storage()
        storage.write_fold_records = AsyncMock(side_effect=OSError("disk"))
        comp = _make_strategy(
            llm=MagicMock(chat=AsyncMock(return_value="记录")), storage=storage
        )
        plan = _plan(
            units=[_unit("t1", 1, 9000, msg_line=2, anchor_line=0)],
            fold_candidates=[_unit("t1", 1, 9000, msg_line=2, anchor_line=0)],
        )
        context = self._context_with_plan(plan)

        assert await comp._fold_session(context, self._task()) is None
        storage.update_session_context_state.assert_not_called()
        assert context.rebuilt_required is False

    @pytest.mark.asyncio
    async def test_state_write_failure_aborts_fold(self):
        """游标落盘异常 → 本次不折叠，messages 维持原样。"""
        storage = self._storage()
        storage.update_session_context_state = AsyncMock(side_effect=OSError("disk"))
        comp = _make_strategy(
            llm=MagicMock(chat=AsyncMock(return_value="概况")), storage=storage
        )
        plan = _plan(
            units=[_unit("t1", 1, 9000, msg_line=2)],
            fold_candidates=[_unit("t1", 1, 9000, msg_line=2)],
        )
        context = self._context_with_plan(plan)

        assert await comp._fold_session(context, self._task()) is None
        assert context.rebuilt_required is False

    @pytest.mark.asyncio
    async def test_allow_fold_false_skips_s0(self):
        """二次 build 后 allow_fold=False：禁止再次折叠，防每轮抖动。"""
        comp = _make_strategy(
            llm=MagicMock(chat=AsyncMock(return_value="概况")),
            storage=self._storage(),
            config=CompressionConfig(token_budget=10000),
        )
        comp._fold_session = AsyncMock()
        context = self._context_with_plan(
            _plan(
                units=[_unit("t1", 1, 9000, msg_line=2)],
                fold_candidates=[_unit("t1", 1, 9000, msg_line=2)],
            )
        )
        context.token_estimate = 9000  # > trigger 8500

        await comp.check_and_compress(context, task=self._task(), allow_fold=False)

        comp._fold_session.assert_not_called()
        assert "s0_fold" not in context.compress_stages



class TestShrinkRecords:
    """S2：整条淘汰最老折叠记录，最少保留 fold_min_records 条。"""

    @staticmethod
    def _strategy(records: list[dict], config=None) -> TaskContextStrategy:
        storage = MagicMock()
        storage.read_fold_records = AsyncMock(return_value=records)
        storage.write_fold_records = AsyncMock(return_value=None)
        return _make_strategy(storage=storage, config=config)

    @staticmethod
    def _task() -> Task:
        return Task(task_id="t_now", user_id="u1", session_id="s1", workspace_id="ws1",
                    description="当前任务")

    @pytest.mark.asyncio
    async def test_drops_oldest_record(self):
        storage = MagicMock()
        storage.read_fold_records = AsyncMock(
            return_value=[
                {"id": 1, "coverage": {}, "text": "一"},
                {"id": 2, "coverage": {}, "text": "二"},
                {"id": 3, "coverage": {}, "text": "三"},
            ]
        )
        storage.write_fold_records = AsyncMock(return_value=None)
        comp = _make_strategy(storage=storage)

        removed = await comp.shrink_records(AssembledContext(), self._task())

        assert removed == 1
        kept = storage.write_fold_records.await_args.args[1]
        assert [r["id"] for r in kept] == [2, 3]

    @pytest.mark.asyncio
    async def test_stops_at_floor(self):
        """已到 fold_min_records（默认 1）→ 不再淘汰，返回 0。"""
        comp = self._strategy([{"id": 1, "coverage": {}, "text": "唯一"}])

        assert await comp.shrink_records(AssembledContext(), self._task()) == 0
        comp._storage.write_fold_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_floor_from_config(self):
        comp = self._strategy(
            [{"id": 1, "coverage": {}, "text": "一"}, {"id": 2, "coverage": {}, "text": "二"}],
            config=CompressionConfig(fold_min_records=2),
        )

        assert await comp.shrink_records(AssembledContext(), self._task()) == 0

    @pytest.mark.asyncio
    async def test_write_failure_keeps_records(self):
        storage = MagicMock()
        storage.read_fold_records = AsyncMock(
            return_value=[{"id": 1, "coverage": {}, "text": "一"}, {"id": 2, "coverage": {}, "text": "二"}]
        )
        storage.write_fold_records = AsyncMock(side_effect=OSError("disk full"))
        comp = _make_strategy(storage=storage)

        assert await comp.shrink_records(AssembledContext(), self._task()) == 0

    @pytest.mark.asyncio
    async def test_no_storage_or_session_returns_zero(self):
        assert (
            await _make_strategy().shrink_records(AssembledContext(), self._task()) == 0
        )
        assert await self._strategy([{"id": 1}]).shrink_records(AssembledContext()) == 0

class TestBuildPlan:
    """_build_plan：候选集合与概况原料。"""

    @staticmethod
    def _manager() -> ContextManager:
        storage = MagicMock()
        storage.read_session_context_state = AsyncMock(return_value={})
        return ContextManager(storage_manager=storage, memory_store=MagicMock())

    @staticmethod
    def _turn(task_id: str, n_loops: int, msg_line: int, anchor_line: int = 0) -> dict:
        return {
            "task_id": task_id,
            "description": f"任务{task_id}",
            "result": f"结果{task_id}",
            "created_at": "2026-09-03T10:00:00",
            "msg_line": msg_line,
            "anchor_line": anchor_line,
            "loops": [
                {"loop_index": i, "thinking_text": "思考", "result": ""}
                for i in range(1, n_loops + 1)
            ],
        }

    def test_fold_candidates_are_prefix_before_keep_window(self):
        cm = self._manager()
        cm._estimate_loop_tokens = staticmethod(lambda loop: 1000)
        task = Task(
            task_id="t_now",
            workspace_id="ws1",
            user_id="u1",
            session_id="s1",
            description="当前任务",
            agent_loops=[AgentLoop(loop_index=1), AgentLoop(loop_index=2)],
        )
        session_ctx = {
            "cursor": {"task_id": "t1", "loop_index": 1, "anchor_line": 2},
            "current_anchor_line": 8,
            "fold_records": [
                {"id": 1, "coverage": {"from": {"task_id": "t0", "loop_index": 1}}, "text": "旧记录"}
            ],
        }
        prev_turns = [self._turn("t1", 3, 2, anchor_line=0), self._turn("t2", 3, 5, anchor_line=3)]

        plan = cm._build_plan(session_ctx, prev_turns, task, total_tokens=9000)

        assert [(u.task_id, u.loop_index) for u in plan.units] == [
            ("t1", 1), ("t1", 2), ("t1", 3),
            ("t2", 1), ("t2", 2), ("t2", 3),
            ("t_now", 1), ("t_now", 2),
        ]
        # keep_min_loops=5 → 尾部 5 个 unit 受保护；前缀（含当前任务轮次）全部可折
        assert [(u.task_id, u.loop_index) for u in plan.fold_candidates] == [
            ("t1", 1), ("t1", 2), ("t1", 3),
        ]
        assert [r.text for r in plan.fold_records] == ["旧记录"]
        assert plan.cursor["anchor_line"] == 2
        assert plan.task_facts["t2"] == {
            "description": "任务t2",
            "result": "结果t2",
            "msg_line": 5,
            "anchor_line": 3,
            "notes": [],
            # chat 的 form 判定要按 task_id 读任务元数据，故 facts 带工作区（Turn 提供）
            "workspace_id": "",
        }
        # 前序 unit 带任务 User 行锚点；当前任务 unit 带 current_anchor_line
        assert {u.anchor_line for u in plan.units[:6]} == {0, 3}
        assert all(u.anchor_line == 8 for u in plan.units[6:])
        # msg_line 仍记录 task_result 行号（时间线核对用），当前任务为 -1
        assert {u.msg_line for u in plan.units[:6]} == {2, 5}
        assert all(u.msg_line == -1 for u in plan.units[6:])

    def test_current_task_loops_are_foldable(self):
        """当前任务轮次也进候选（游标锚在它自己的 User 行），不再是硬保护。"""
        cm = self._manager()
        cm._estimate_loop_tokens = staticmethod(lambda loop: 1000)
        cm._config = CompressionConfig(keep_min_loops=1)
        task = Task(
            task_id="t_now", workspace_id="ws1", user_id="u1", session_id="s1",
            description="当前任务",
            agent_loops=[AgentLoop(loop_index=i) for i in (1, 2, 3)],
        )
        session_ctx = {"current_anchor_line": 0}

        plan = cm._build_plan(session_ctx, [], task, total_tokens=3000)

        assert [(u.task_id, u.loop_index) for u in plan.fold_candidates] == [
            ("t_now", 1), ("t_now", 2),
        ]
        assert all(u.anchor_line == 0 for u in plan.fold_candidates)

    def test_trigger_and_target_derive_from_budget(self):
        cm = self._manager()
        cm._config = CompressionConfig(token_budget=200000)
        task = Task(
            task_id="t_now", user_id="u1", session_id="s1",
            workspace_id="ws1", description="d",
        )

        plan = cm._build_plan({}, [], task, total_tokens=10)

        assert plan.trigger_tokens == 170000
        assert plan.target_tokens == 30000
        assert plan.over_trigger is False


class TestPrefixStability:
    """不变量 I1：非折叠期间，历史前缀逐字节不变，新任务只在尾部追加。"""

    @staticmethod
    def _manager() -> ContextManager:
        storage = MagicMock()
        storage.read_session_pinned = AsyncMock(return_value=[])
        memory_store = MagicMock()
        memory_store.version = 0
        cm = ContextManager(storage_manager=storage, memory_store=memory_store)
        cm._build_stable_context = AsyncMock(
            return_value=StableContext(system_prompt="人设系统提示")
        )
        cm._resolve_dynamic_tools_instruction = MagicMock(return_value="")
        cm._process_images = AsyncMock(side_effect=lambda msgs: msgs)
        return cm

    @staticmethod
    def _turn(task_id: str, description: str, result: str) -> dict:
        return {
            "task_id": task_id,
            "description": description,
            "result": result,
            "created_at": "2026-09-03T10:00:00",
            "msg_line": 0,
            "loops": [],
        }

    @staticmethod
    def _task(task_id: str, description: str) -> Task:
        return Task(
            task_id=task_id,
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description=description,
            created_at="2026-09-03T10:00:00",
        )

    @pytest.mark.asyncio
    async def test_appending_new_task_keeps_history_prefix(self):
        """t_new 完成后进入轮次区：此前已注入的全部消息字节不变。"""
        cm = self._manager()
        record_text = "【历史折叠记录 1｜覆盖 t0#1 → t0#3】\n第 1 次折叠"
        turns_ab = [self._turn("t1", "任务一", "结论一"), self._turn("t2", "任务二", "结论二")]
        turn_new = self._turn("t_new", "任务三", "结论三")

        cm._load_session_context = AsyncMock(
            return_value={
                "fold_records": [
                    {
                        "id": 1,
                        "coverage": {"from": {"task_id": "t0", "loop_index": 1},
                                     "to": {"task_id": "t0", "loop_index": 3}},
                        "text": "第 1 次折叠",
                    }
                ],
                "prev_task_turns": turns_ab,
                "cursor": {},
            }
        )
        ctx_a = await cm.build(self._task("t_new", "任务三"))
        # 当前任务的用户输入消息索引：其之前全部是「历史前缀」
        boundary = next(
            i for i, m in enumerate(ctx_a.messages) if "任务三" in m.text_content
        )
        prefix_a = ctx_a.messages[:boundary]

        cm._load_session_context = AsyncMock(
            return_value={
                "fold_records": [
                    {
                        "id": 1,
                        "coverage": {"from": {"task_id": "t0", "loop_index": 1},
                                     "to": {"task_id": "t0", "loop_index": 3}},
                        "text": "第 1 次折叠",
                    }
                ],
                "prev_task_turns": turns_ab + [turn_new],
                "cursor": {},
            }
        )
        ctx_b = await cm.build(self._task("t_next", "任务四"))

        assert ctx_b.messages[: len(prefix_a)] == prefix_a
        # 新任务确实以「追加」方式出现（概况段数不变）
        assert [m.role for m in ctx_b.messages[: boundary + 2]] == [
            "system",
            "user",
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert ctx_b.messages[1].text_content == record_text

    @pytest.mark.asyncio
    async def test_no_record_message_before_first_fold(self):
        """从未折叠过 → 不注入折叠记录消息，历史区从 system 之后直接开始。"""
        cm = self._manager()
        cm._load_session_context = AsyncMock(
            return_value={
                "fold_records": [],
                "prev_task_turns": [self._turn("t1", "任务一", "结论一")],
                "cursor": {},
            }
        )

        ctx = await cm.build(self._task("t_new", "任务三"))

        assert ctx.messages[0].role == "system"
        assert ctx.messages[1].role == "user"
        assert "任务一" in ctx.messages[1].text_content


class TestTwoStageRebuild:
    """父类模板方法的两段式 build：S0 折叠后重装一次，且二次不再折叠。"""

    @staticmethod
    def _strategy(first: AssembledContext, second: AssembledContext, calls: list[bool]):
        strategy = TaskContextStrategy(
            MagicMock(build=AsyncMock(side_effect=[first, second])),
            MagicMock(),
        )

        async def _compress(context, task=None, allow_fold=True):
            calls.append(allow_fold)
            return context

        strategy.check_and_compress = _compress  # type: ignore[method-assign]
        return strategy

    @pytest.mark.asyncio
    async def test_fold_triggers_exactly_one_rebuild(self):
        calls: list[bool] = []
        strategy = self._strategy(
            AssembledContext(prompt="折叠前", rebuilt_required=True, token_estimate=9000),
            AssembledContext(prompt="折叠后", token_estimate=1000),
            calls,
        )
        task = Task(
            task_id="t_now", user_id="u1", session_id="s1",
            workspace_id="ws1", description="d",
        )

        result = await strategy.assemble(task)

        assert strategy._context.build.await_count == 2
        # 二次检查必须禁止再折叠（每轮最多一次折叠 + 一次重建）
        assert calls == [True, False]
        assert "s0_fold_rebuilt" in result.compress_stages
        assert result.rebuilt_required is False
        assert result.prompt == "折叠后"

    @pytest.mark.asyncio
    async def test_no_fold_means_single_build(self):
        calls: list[bool] = []
        strategy = self._strategy(
            AssembledContext(prompt="未折叠", rebuilt_required=False, token_estimate=100),
            AssembledContext(prompt="不应发生"),
            calls,
        )
        task = Task(
            task_id="t_now", user_id="u1", session_id="s1",
            workspace_id="ws1", description="d",
        )

        result = await strategy.assemble(task)

        assert strategy._context.build.await_count == 1
        assert calls == [True]
        assert result.prompt == "未折叠"
        assert result.compress_stages == []


class TestCursorStateStorage:
    """context_state.json 读写与带行号消息读取（真实存储实现）。"""

    @pytest.fixture(params=["memory", "file"])
    def storage(self, request, tmp_path):
        from crescent.storage.in_memory_stores import InMemoryAppendStore, InMemoryStateStore
        from crescent.storage.storage_manager import StorageManager

        if request.param == "memory":
            return StorageManager(
                InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://test"
            )
        from crescent.storage.file_stores import FileAppendStore, FileStateStore

        return StorageManager(
            FileStateStore(str(tmp_path / "state")),
            FileAppendStore(str(tmp_path / "append")),
            base_dir=str(tmp_path),
        )

    @pytest.mark.asyncio
    async def test_missing_state_returns_empty(self, storage):
        assert await storage.read_session_context_state("s1") == {}

    @pytest.mark.asyncio
    async def test_update_merges_incrementally(self, storage):
        """read-modify-write：折叠只提交变化字段，旧字段不丢。"""
        await storage.update_session_context_state(
            "s1", {"cursor": {"task_id": "t1", "loop_index": 0, "msg_line": 2}}
        )
        merged = await storage.update_session_context_state(
            "s1", {"overview": "概况", "overview_revision": 1}
        )

        assert merged["cursor"]["msg_line"] == 2
        assert merged["overview"] == "概况"
        state = await storage.read_session_context_state("s1")
        assert state["overview_revision"] == 1

    @pytest.mark.asyncio
    async def test_reset_clears_cursor(self, storage):
        await storage.update_session_context_state("s1", {"cursor": {"msg_line": 9}})

        await storage.reset_session_context_state("s1")

        assert await storage.read_session_context_state("s1") == {}

    @pytest.mark.asyncio
    async def test_clear_session_messages_resets_cursor(self, storage):
        """/clear 后旧游标必须作废，否则 msg_line 指向不存在的位置。"""
        await storage.append_session_message("s1", {"role": "user", "content": "m"})
        await storage.update_session_context_state("s1", {"cursor": {"msg_line": 0}})

        await storage.clear_session_messages("s1")

        assert await storage.read_session_context_state("s1") == {}

    @pytest.mark.asyncio
    async def test_get_messages_from_indexed_returns_physical_lines(self, storage):
        for i in range(5):
            await storage.append_session_message(
                "s1", {"type": "task_result", "task_id": f"task_{i}", "content": f"m{i}"}
            )

        records = await storage.get_messages_from_indexed("s1", 2)

        assert [line for line, _ in records] == [2, 3, 4]
        assert [rec["task_id"] for _, rec in records] == ["task_2", "task_3", "task_4"]
        assert await storage.get_session_message_count("s1") == 5

    @pytest.mark.asyncio
    async def test_read_from_indexed_zero_and_overflow(self, storage):
        """start_line<=0 等价全量读取；越界返回空（触发上层冷启动分支）。"""
        await storage.append_session_message("s1", {"role": "user", "content": "only"})

        all_lines = await storage.get_messages_from_indexed("s1", 0)
        assert all_lines == [(0, {"role": "user", "content": "only"})]
        assert await storage.get_messages_from_indexed("s1", -3) == [
            (0, {"role": "user", "content": "only"})
        ]
        assert await storage.get_messages_from_indexed("s1", 7) == []
        assert await storage.get_messages_from_indexed("nope", 0) == []


class TestFoldRecordStorage:
    """折叠记录与游标的真实存储往返（memory / file 两种后端）。"""

    @pytest.fixture(params=["memory", "file"])
    def storage(self, request, tmp_path):
        from crescent.storage.in_memory_stores import InMemoryAppendStore, InMemoryStateStore
        from crescent.storage.storage_manager import StorageManager

        if request.param == "memory":
            return StorageManager(
                InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://test"
            )
        from crescent.storage.file_stores import FileAppendStore, FileStateStore

        return StorageManager(
            FileStateStore(str(tmp_path / "state")),
            FileAppendStore(str(tmp_path / "append")),
            base_dir=str(tmp_path),
        )

    @staticmethod
    def _task() -> Task:
        return Task(task_id="t_now", user_id="u1", session_id="s1", workspace_id="ws1",
                    description="当前任务")

    @pytest.mark.asyncio
    async def test_fold_persists_record_and_cursor(self, storage):
        """一次折叠：fold_records/ 目录出现一条记录文件，且游标随后落盘。"""
        llm = MagicMock(chat=AsyncMock(return_value="  记录正文  "))
        comp = _make_strategy(llm=llm, storage=storage)
        plan = _plan(
            units=[
                _unit("t1", 1, 4000, msg_line=2, anchor_line=0, text="t1 的过程"),
                _unit("t2", 1, 4000, msg_line=5, anchor_line=3, text="t2 的过程"),
            ],
            fold_candidates=[_unit("t1", 1, 4000, msg_line=2, anchor_line=0, text="t1 的过程")],
            task_facts={"t1": {"description": "任务1", "msg_line": 2}},
        )

        result = await comp._fold_session(
            AssembledContext(plan=plan, token_estimate=plan.total_tokens), self._task()
        )

        assert result is not None and result.rebuilt_required is True
        records = await storage.read_fold_records("s1")
        assert len(records) == 1
        assert records[0]["coverage"] == {
            "from": {"task_id": "t1", "loop_index": 1},
            "to": {"task_id": "t1", "loop_index": 1},
        }
        assert records[0]["text"] == "记录正文"
        state = await storage.read_session_context_state("s1")
        assert state["cursor"] == {"task_id": "t2", "loop_index": 1, "anchor_line": 3}

    @pytest.mark.asyncio
    async def test_shrink_then_clear_round_trip(self, storage):
        """S2 淘汰后文件里只剩新记录；/clear 会把记录文件一并清空。"""
        comp = _make_strategy(storage=storage)
        await storage.write_fold_records(
            "s1",
            [
                {"id": 1, "coverage": {}, "text": "一"},
                {"id": 2, "coverage": {}, "text": "二"},
                {"id": 3, "coverage": {}, "text": "三"},
            ],
        )

        assert await comp.shrink_records(AssembledContext(), self._task()) == 1
        kept = await storage.read_fold_records("s1")
        assert [r["id"] for r in kept] == [2, 3]

        await storage.clear_session_messages("s1")
        assert await storage.read_fold_records("s1") == []

    @pytest.mark.asyncio
    async def test_records_live_in_separate_files(self, storage):
        """物理形态：一条记录一个文件，文件名按 id 零填充（字典序 = 时间序）。"""
        await storage.write_fold_records(
            "s1",
            [
                {"id": 1, "coverage": {}, "text": "一"},
                {"id": 2, "coverage": {}, "text": "二"},
            ],
        )
        paths = await storage._state.list_files("sessions/s1/fold_records")
        assert sorted(paths) == [
            "sessions/s1/fold_records/000001.json",
            "sessions/s1/fold_records/000002.json",
        ]
        # 不再有旧的单文件形态
        assert not await storage._state.exists("sessions/s1/fold_records.json")

    @pytest.mark.asyncio
    async def test_write_drops_evicted_record_file(self, storage):
        """全量对齐：不在列表中的记录文件被删除（整条淘汰 = 删一个文件）。"""
        await storage.write_fold_records(
            "s1", [{"id": 1, "text": "一"}, {"id": 2, "text": "二"}]
        )
        await storage.write_fold_records("s1", [{"id": 2, "text": "二"}])
        paths = await storage._state.list_files("sessions/s1/fold_records")
        assert paths == ["sessions/s1/fold_records/000002.json"]
        assert [r["id"] for r in await storage.read_fold_records("s1")] == [2]

    @pytest.mark.asyncio
    async def test_legacy_single_file_is_migrated(self, storage):
        """旧形态（fold_records.json 数组）首次读取时迁移成分文件。"""
        await storage._state.write(
            "sessions/s1/fold_records.json",
            [{"id": 1, "text": "一"}, {"id": 2, "text": "二"}],
        )
        records = await storage.read_fold_records("s1")
        assert [r["id"] for r in records] == [1, 2]
        assert not await storage._state.exists("sessions/s1/fold_records.json")
        assert len(await storage._state.list_files("sessions/s1/fold_records")) == 2

    @pytest.mark.asyncio
    async def test_corrupt_record_file_is_skipped(self, storage):
        """单条文件损坏只丢该条，其余记录仍可读（分文件相对单文件数组的收益）。"""
        await storage.write_fold_records(
            "s1", [{"id": 1, "text": "一"}, {"id": 2, "text": "二"}]
        )
        await storage._state.write("sessions/s1/fold_records/000001.json", "坏数据")
        records = await storage.read_fold_records("s1")
        assert [r["id"] for r in records] == [2]

    @pytest.mark.asyncio
    async def test_duplicate_ids_do_not_overwrite(self, storage):
        """id 缺失/重复时按序号补位，两条记录不会落到同一文件。"""
        await storage.write_fold_records("s1", [{"text": "一"}, {"text": "二"}])
        paths = await storage._state.list_files("sessions/s1/fold_records")
        assert len(paths) == 2
        assert sorted(r["text"] for r in await storage.read_fold_records("s1")) == ["一", "二"]
