#!/usr/bin/env python3
"""chat 模式策略测试：Round 保护窗 / form 分段 / ① 历史记忆 / ⑥ 排除 / 折叠原子性。

设计文档: docs/审查与方案/上下文压缩定稿速查.md（chat 节）
         docs/实现细节/上下文压缩与数据流图.md §10.7
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.capability.context.context_manager import ContextManager
from crescent.capability.context.memory_store import MemoryStore
from crescent.capability.context.pipeline import ContextPipeline
from crescent.capability.context.registry import ContextRegistry
from crescent.capability.context.rounds import RoundSpan
from crescent.capability.context.strategies import register_strategies
from crescent.capability.context.strategies.chat import (
    FORM_CHAT,
    FORM_PROCESS,
    ChatContextStrategy,
)
from crescent.models.context import (
    AssembledContext,
    CompressionConfig,
    ContextPlan,
    ContextUnit,
    FoldRecord,
)
from crescent.models.task import Task

_BASE = datetime(2026, 10, 10, 12, 0, 0)


def _ts(minutes: float) -> str:
    return (_BASE + timedelta(minutes=minutes)).isoformat()


def _task(
    task_id: str = "t_cur",
    *,
    loops: int = 1,
    session_id: str = "s1",
    created_at: str = "",
) -> Task:
    return Task(
        task_id=task_id,
        user_id="u1",
        session_id=session_id,
        workspace_id="ws1",
        description="今天聊聊",
        created_at=created_at or _ts(60),
        agent_loops=[{"loop_index": i} for i in range(loops)],
    )


def _turn(task_id: str, start: float, end: float | None = None) -> dict:
    return {
        "task_id": task_id,
        "description": f"任务 {task_id}",
        "result": "结论",
        "created_at": _ts(start),
        "finished_at": _ts(end) if end is not None else "",
        "workspace_id": "ws1",
    }


def _unit(
    task_id: str,
    loop_index: int,
    *,
    tokens: int = 10,
    text: str = "内容",
    anchor: int = 1,
) -> ContextUnit:
    return ContextUnit(
        task_id=task_id,
        loop_index=loop_index,
        tokens=tokens,
        text=text,
        msg_line=anchor,
        anchor_line=anchor,
    )


def _storage() -> MagicMock:
    storage = MagicMock()
    storage.read_rounds = AsyncMock(return_value=[])
    storage.append_round = AsyncMock()
    storage.read_fold_records = AsyncMock(return_value=[])
    storage.write_fold_records = AsyncMock()
    storage.update_session_context_state = AsyncMock()
    storage.read_session_context_state = AsyncMock(return_value={})
    storage.get_user_memory = AsyncMock(return_value=[])
    storage.get_workspace_memory = AsyncMock(return_value=[])
    storage.record_memory_round = AsyncMock()
    return storage


def _strategy(
    *,
    llm_text: str = "折叠正文",
    config: CompressionConfig | None = None,
    storage: MagicMock | None = None,
) -> tuple[ChatContextStrategy, MagicMock, ContextManager]:
    storage = storage or _storage()
    cm = ContextManager(storage_manager=storage, memory_store=MemoryStore())
    llm = MagicMock()
    llm.chat = AsyncMock(return_value=llm_text)
    strat = ChatContextStrategy(cm, llm, config=config, storage_manager=storage)
    return strat, storage, cm


def _entry(
    key: str,
    *,
    ts: float,
    sessions=("s1",),
    tasks=(),
    active=True,
    status: str | None = None,
) -> dict:
    """一条 storage 形态的记忆条目。

    ``status`` 为 None 时**不带** status 键（模拟迁移前的旧数据，只有 ``active``）；
    显式传入则模拟迁移后的新数据（``memory_is_active`` 会优先读 status）。
    """
    entry = {
        "key": key,
        "type": "fact",
        "value": f"记忆 {key}",
        "active": active,
        "ts": _ts(ts),
        "source_session_ids": list(sessions),
        "source_task_ids": list(tasks),
    }
    if status is not None:
        entry["status"] = status
    return entry


class TestMetaAndRegistration:
    """meta 与注册链路（待办 6：compression_mode → 策略实例）。"""

    def test_meta(self):
        strat, _, _ = _strategy()
        assert strat.meta.mode == "chat"
        assert strat.meta.display_name == "陪伴连续性"

    def test_register_strategies_and_pipeline_resolve(self):
        storage = _storage()
        cm = ContextManager(storage_manager=storage, memory_store=MemoryStore())
        registry = ContextRegistry()
        modes = register_strategies(
            registry,
            context_manager=cm,
            llm_engine=MagicMock(),
            config=CompressionConfig(),
            chat_config=CompressionConfig(chat_round_max_tasks=7),
            storage_manager=storage,
        )
        assert set(modes) == {"task", "chat"}
        pipeline = ContextPipeline(registry, default_mode="task")
        task = Task(
            task_id="t1",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="d",
            metadata={"compression_mode": "chat"},
        )
        resolved = pipeline.resolve(task)
        assert isinstance(resolved, ChatContextStrategy)
        assert resolved.config.chat_round_max_tasks == 7


class TestResolveRounds:
    """Round 前向分区 + 保护窗（chat 的折叠边界来源）。"""

    @pytest.mark.asyncio
    async def test_gap_closes_round_and_persists_anchor(self):
        strat, storage, _ = _strategy()
        prep = {"prev_task_turns": [_turn("t1", 0, 2), _turn("t2", 40, 42)]}
        units = [_unit("t1", 0), _unit("t2", 0), _unit("t_cur", 0)]
        protected = await strat._resolve_rounds(_task(), prep, units)

        # t1 → t2 间隔 38 分钟 > 30：t1 封口；t2 → 当前任务 18 分钟：同属开放组
        assert [set(r.task_ids) for r in protected] == [{"t1"}, {"t2", "t_cur"}]
        storage.append_round.assert_awaited_once()
        record = storage.append_round.await_args.args[1]
        assert record["end_task_id"] == "t1"
        assert record["closed"] is True

    @pytest.mark.asyncio
    async def test_max_tasks_closes_round(self):
        strat, storage, _ = _strategy(
            config=CompressionConfig(chat_round_max_tasks=2, chat_round_gap_minutes=600)
        )
        prep = {
            "prev_task_turns": [
                _turn("t1", 0, 1),
                _turn("t2", 2, 3),
                _turn("t3", 4, 5),
            ]
        }
        units = [_unit(f"t{i}", 0) for i in ("t1", "t2", "t3")] + [_unit("t_cur", 0)]
        protected = await strat._resolve_rounds(_task(), prep, units)
        # 满 2 个 Task 即封口（在第 3 个 Task 到来时）：[t1,t2] 已封口，[t3,cur] 开放
        assert [set(r.task_ids) for r in protected] == [{"t1", "t2"}, {"t3", "t_cur"}]
        assert storage.append_round.await_count == 1

    @pytest.mark.asyncio
    async def test_existing_anchor_is_reused(self):
        storage = _storage()
        storage.read_rounds = AsyncMock(
            return_value=[{"index": 0, "task_ids": ["t1"], "closed": True, "end_task_id": "t1"}]
        )
        strat, _, _ = _strategy(storage=storage)
        prep = {"prev_task_turns": [_turn("t1", 0, 1), _turn("t2", 40, 41)]}
        units = [_unit("t2", 0), _unit("t_cur", 0)]
        protected = await strat._resolve_rounds(_task(), prep, units)
        # 已有锚点 t1：只从 t1 之后分区 → [t2, cur] 同开放组，且无新增封口
        assert [set(r.task_ids) for r in protected] == [{"t1"}, {"t2", "t_cur"}]
        storage.append_round.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_read_failure_falls_back_to_full_partition(self):
        storage = _storage()
        storage.read_rounds = AsyncMock(side_effect=RuntimeError("坏文件"))
        strat, _, _ = _strategy(storage=storage)
        prep = {"prev_task_turns": [_turn("t1", 0, 1), _turn("t2", 40, 41)]}
        protected = await strat._resolve_rounds(
            _task(), prep, [_unit("t1", 0), _unit("t2", 0), _unit("t_cur", 0)]
        )
        assert len(protected) == 2


class TestFoldFloor:
    """折叠边界 = 保护窗起点与 loop 硬下限的更早者。"""

    def test_round_floor_wins_when_earlier(self):
        strat, _, _ = _strategy()
        units = [_unit("t1", i) for i in range(10)] + [_unit("t2", i) for i in range(10)]
        protected = [RoundSpan(index=1, task_ids=("t2",), closed=False)]
        # 保护窗起点 10 < loop 硬下限 15：按 Round 边界折得更少 → 取 10
        assert strat._fold_floor(units, protected) == 10

    def test_loop_floor_wins_when_earlier(self):
        strat, _, _ = _strategy()
        units = [_unit("t1", i) for i in range(10)] + [_unit("t2", i) for i in range(2)]
        protected = [RoundSpan(index=1, task_ids=("t2",), closed=False)]
        # keep_min_loops=5 → 硬下限 7；保护窗起点 10 会折更多，取更早者 7
        assert strat._fold_floor(units, protected) == 7

    def test_empty_protection_keeps_loop_floor(self):
        strat, _, _ = _strategy()
        units = [_unit("t1", i) for i in range(8)]
        assert strat._fold_floor(units, []) == 3


class TestSegmentByForm:
    """form 分段：同 form 连续区段一条记录，form 变化处必须切开。"""

    @pytest.mark.asyncio
    async def test_consecutive_same_form_merges(self):
        strat, _, cm = _strategy()
        cm.get_task_total_loops = AsyncMock(
            side_effect=lambda tid, ws: {"t1": 1, "t2": 4, "t3": 1}[tid]
        )
        units = (
            [_unit("t1", 0)]
            + [_unit("t2", i) for i in range(3)]
            + [_unit("t3", 0)]
        )
        plan = ContextPlan(units=units, task_facts={"t1": {}, "t2": {}, "t3": {}})
        segments = await strat._segment_by_form(plan, units, _task(loops=1))
        assert [form for form, _ in segments] == [FORM_CHAT, FORM_PROCESS, FORM_CHAT]
        assert [len(seg) for _, seg in segments] == [1, 3, 1]

    @pytest.mark.asyncio
    async def test_current_task_uses_live_loops(self):
        strat, _, _ = _strategy()
        plan = ContextPlan(units=[_unit("t_cur", 0)], task_facts={})
        segments = await strat._segment_by_form(plan, plan.units, _task(loops=3))
        assert segments[0][0] == FORM_PROCESS

    @pytest.mark.asyncio
    async def test_missing_summary_degrades_to_chat(self):
        strat, _, cm = _strategy()
        cm.get_task_total_loops = AsyncMock(return_value=-1)
        plan = ContextPlan(units=[_unit("t1", 0)], task_facts={"t1": {}})
        segments = await strat._segment_by_form(plan, plan.units, _task())
        assert segments[0][0] == FORM_CHAT


class TestHistoryMemoryPool:
    """① 池口径：溯源过滤（绝不按内容相似）+ 不补位。"""

    def _plan(self) -> ContextPlan:
        units = [_unit("t1", 0), _unit("t2", 0), _unit("t_cur", 0)]
        return ContextPlan(
            units=units,
            fold_candidates=units[:1],
            task_facts={"t1": {}, "t2": {}},
        )

    @pytest.mark.asyncio
    async def test_source_filter_rules(self):
        storage = _storage()
        storage.get_user_memory = AsyncMock(
            return_value=[
                _entry("k_visible", ts=10, tasks=("t2",)),  # 来源仍在上下文 → 跳过
                _entry("k_folded", ts=9, tasks=("t1",)),  # 来源已折叠 → 收录
                _entry("k_other_session", ts=8, sessions=("s_other",), tasks=("t2",)),
                _entry("k_no_source", ts=7, tasks=()),  # 本会话但无溯源 → 跳过
                _entry("k_inactive", ts=6, tasks=("t1",), active=False),
            ]
        )
        strat, _, _ = _strategy(storage=storage)
        plan = self._plan()
        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)
        assert [e["key"] for e in picked] == ["k_folded", "k_other_session"]

    @pytest.mark.asyncio
    async def test_archived_and_deleted_status_are_skipped(self):
        """storage 返回的是全部状态，① 必须自己筛掉 archived / deleted。

        回归：原先筛的是裸 ``active`` 字段（迁移后该字段已不存在，状态落在
        ``status`` 上），``e.get("active", True)`` 恒为 True → 过滤为空操作，
        用户刚删掉的记忆会重新出现在上下文里。
        """
        storage = _storage()
        storage.get_user_memory = AsyncMock(
            return_value=[
                _entry("k_active", ts=5, tasks=("t1",), status="active"),
                _entry("k_archived", ts=4, tasks=("t1",), status="archived"),
                _entry("k_deleted", ts=3, tasks=("t1",), status="deleted"),
                _entry("k_legacy_inactive", ts=2, tasks=("t1",), active=False),
            ]
        )
        strat, _, _ = _strategy(storage=storage)
        plan = self._plan()
        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)
        assert [e["key"] for e in picked] == ["k_active"]

    @pytest.mark.asyncio
    async def test_archived_filter_covers_workspace_pool(self):
        """两份 loader 合并后统一过滤（工作区池同样不能漏 archived）。"""
        storage = _storage()
        storage.get_user_memory = AsyncMock(
            return_value=[_entry("k_user_ok", ts=1, tasks=("t1",), status="active")]
        )
        storage.get_workspace_memory = AsyncMock(
            return_value=[_entry("k_ws_archived", ts=5, tasks=("t1",), status="archived")]
        )
        strat, _, _ = _strategy(storage=storage)
        plan = self._plan()
        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)
        assert [e["key"] for e in picked] == ["k_user_ok"]

    @pytest.mark.asyncio
    async def test_stops_at_want_without_backfill(self):
        storage = _storage()
        storage.get_user_memory = AsyncMock(
            return_value=[_entry(f"k{i}", ts=i, tasks=("t1",)) for i in range(9)]
        )
        strat, _, _ = _strategy(
            storage=storage, config=CompressionConfig(chat_memory_recent_n=5)
        )
        plan = self._plan()
        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)
        assert [e["key"] for e in picked] == ["k8", "k7", "k6", "k5", "k4"]

    @pytest.mark.asyncio
    async def test_scan_depth_limits_candidates(self):
        storage = _storage()
        storage.get_user_memory = AsyncMock(
            return_value=[_entry(f"k{i}", ts=i, tasks=("t1",)) for i in range(9)]
        )
        strat, _, _ = _strategy(
            storage=storage,
            config=CompressionConfig(chat_memory_recent_n=5, chat_memory_scan_depth=3),
        )
        plan = self._plan()
        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)
        assert [e["key"] for e in picked] == ["k8", "k7", "k6"]

    @pytest.mark.asyncio
    async def test_workspace_memory_merges_and_sorts_by_ts(self):
        storage = _storage()
        storage.get_user_memory = AsyncMock(return_value=[_entry("k_user", ts=1, tasks=("t1",))])
        storage.get_workspace_memory = AsyncMock(
            return_value=[_entry("k_ws", ts=5, tasks=("t1",))]
        )
        strat, _, _ = _strategy(storage=storage)
        plan = self._plan()
        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)
        assert [e["key"] for e in picked] == ["k_ws", "k_user"]


class TestMergedRecallNoDoubleAccounting:
    """⑥ 合并召回（chat 模式）不得让两份记忆池重复记账。

    回归：``_build_stable_context`` 曾先按单 scope 各加载一遍（``_load_user_memories``
    / ``_load_workspace_memories``，各自 ``_record_memory_round`` 记一轮曝光），
    再用 ``_load_related_memories`` 的结果整体覆盖——被覆盖的渲染模型根本看不见，
    但曝光已经记上了 → ``exposure_strength`` 翻倍，压低 ``compute_freq`` 并提前
    触发归档，同时污染相似度日志（干扰 τ 标定）。
    """

    async def _stable(self, cm: ContextManager, *, related_memory_n: int):
        """跑一次 ``_build_stable_context``，记忆三个入口全部 mock。"""
        cm._load_workspace_persona = AsyncMock(return_value="人设")
        cm._load_workspace_config = AsyncMock(return_value={})
        cm._resolve_stable_tools = AsyncMock(return_value=("", [], [], ""))
        cm._load_user_memories = AsyncMock(return_value="用户单 scope")
        cm._load_workspace_memories = AsyncMock(return_value="工作区单 scope")
        cm._load_related_memories = AsyncMock(return_value=("用户合并", "工作区合并"))
        return await cm._build_stable_context(_task(), related_memory_n=related_memory_n)

    @pytest.mark.asyncio
    async def test_chat_merged_recall_skips_single_scope_loads(self):
        _, _, cm = _strategy()
        stable = await self._stable(cm, related_memory_n=5)

        cm._load_user_memories.assert_not_awaited()
        cm._load_workspace_memories.assert_not_awaited()
        cm._load_related_memories.assert_awaited_once()
        assert stable.user_memory_text == "用户合并"
        assert stable.workspace_memory_text == "工作区合并"

    @pytest.mark.asyncio
    async def test_task_mode_still_loads_both_scopes(self):
        """task 模式（related_memory_n=0）行为不变：两份记忆各自成段。"""
        _, _, cm = _strategy()
        stable = await self._stable(cm, related_memory_n=0)

        cm._load_user_memories.assert_awaited_once()
        cm._load_workspace_memories.assert_awaited_once()
        cm._load_related_memories.assert_not_awaited()
        assert stable.user_memory_text == "用户单 scope"
        assert stable.workspace_memory_text == "工作区单 scope"

    @pytest.mark.asyncio
    async def test_workspace_context_still_resolves_bindings_when_memory_skipped(self):
        """跳过工作区记忆时，overlay / bindings 仍要正常解析出来。"""
        _, _, cm = _strategy()
        cm._load_workspace_persona = AsyncMock(return_value="人设")
        cm._load_workspace_config = AsyncMock(
            return_value={"prompt_overlay": "覆盖段", "skill_bindings": ["sk"], "tool_bindings": []}
        )
        cm._resolve_stable_tools = AsyncMock(return_value=("", [], [], ""))
        cm._load_workspace_memories = AsyncMock(return_value="不该被调用")
        cm._load_user_memories = AsyncMock(return_value="")
        cm._load_related_memories = AsyncMock(return_value=("", ""))

        await cm._build_stable_context(_task(), related_memory_n=5)

        cm._load_workspace_memories.assert_not_awaited()
        # _resolve_stable_tools(task, persona_prompt, skill_bindings, tool_bindings, ...)
        cm._resolve_stable_tools.assert_awaited_once()
        args = cm._resolve_stable_tools.await_args.args
        assert args[1] == "人设"
        assert args[2] == ["sk"]  # overlay / skill_bindings 照样解析出来了


class TestRelatedMemorySelection:
    """⑥ 相关记忆：两份合并、排除 ①、按条数上限。"""

    def _cm(self) -> tuple[ContextManager, MemoryStore, MagicMock]:
        storage = _storage()
        store = MemoryStore()
        store.load_index(
            "u1",
            [
                {"key": "u1", "type": "preference", "value": "喜欢咖啡", "scope": "user",
                 "importance": 5, "active": True, "ts": _ts(0)},
                {"key": "u2", "type": "fact", "value": "在长沙", "scope": "user",
                 "importance": 1, "active": True, "ts": _ts(1)},
            ],
        )
        store.load_index(
            "u1:ws1",
            [
                {"key": "w1", "type": "project_fact", "value": "项目在 D 盘", "scope": "workspace",
                 "importance": 4, "active": True, "ts": _ts(2)},
            ],
        )
        cm = ContextManager(storage_manager=storage, memory_store=store)
        return cm, store, storage

    @pytest.mark.asyncio
    async def test_merges_scopes_and_excludes_history(self):
        cm, _, storage = self._cm()
        user_text, ws_text = await cm._load_related_memories(
            "u1", "ws1", query="", exclude_keys={"u1"}, max_entries=5
        )
        assert "喜欢咖啡" not in user_text
        assert "在长沙" in user_text
        assert "项目在 D 盘" in ws_text
        assert user_text.startswith("用户记忆:")
        assert ws_text.startswith("工作空间记忆:")

    @pytest.mark.asyncio
    async def test_max_entries_caps_each_scope_pool(self):
        """max_entries 只截断检索段；必现段是硬保证，不参与竞争。"""
        cm, store, _ = self._cm()
        # 用户池：1 条必现候选（importance 5）+ 2 条普通条目
        store.load_index(
            "u1",
            [
                {"key": "u1", "type": "preference", "value": "喜欢咖啡", "scope": "user",
                 "importance": 5, "active": True, "ts": _ts(0)},
                {"key": "u2", "type": "fact", "value": "在长沙", "scope": "user",
                 "importance": 2, "active": True, "ts": _ts(1)},
                {"key": "u3", "type": "fact", "value": "在上海", "scope": "user",
                 "importance": 1, "active": True, "ts": _ts(2)},
            ],
        )
        user_text, ws_text = await cm._load_related_memories(
            "u1", "ws1", query="", max_entries=1
        )
        # 必现段（weight≥4 且 importance≥4）不受 max_entries 影响
        assert "喜欢咖啡" in user_text
        assert "项目在 D 盘" in ws_text
        # 检索段：用户池与工作区池合并后按分数取前 1（u2 权重高于 u3）
        assert "在长沙" in user_text
        assert "在上海" not in user_text

    @pytest.mark.asyncio
    async def test_expired_entries_are_filtered_out(self):
        """候选池要求「未过期」（§9.3）：valid_until 已过的不进必现段也不进检索段。"""
        storage = _storage()
        store = MemoryStore()
        store.load_index(
            "u1",
            [
                {"key": "u1", "type": "preference", "value": "临时优惠码 8 折", "scope": "user",
                 "importance": 5, "weight": 5, "valid_until": "2020-01-01", "ts": _ts(0)},
                {"key": "u2", "type": "fact", "value": "在长沙", "scope": "user",
                 "importance": 3, "ts": _ts(1)},
            ],
        )
        cm = ContextManager(storage_manager=storage, memory_store=store)

        user_text, _ = await cm._load_related_memories("u1", "ws1", query="", max_entries=5)

        assert "临时优惠码" not in user_text
        assert "在长沙" in user_text

    @pytest.mark.asyncio
    async def test_future_valid_until_still_injected(self):
        """未到期的时效记忆照常在场（过滤只看 valid_until 与今天的关系）。"""
        storage = _storage()
        store = MemoryStore()
        store.load_index(
            "u1",
            [
                {"key": "u1", "type": "preference", "value": "年度会员到年底", "scope": "user",
                 "importance": 5, "weight": 5, "valid_until": "2999-12-31", "ts": _ts(0)},
            ],
        )
        cm = ContextManager(storage_manager=storage, memory_store=store)

        user_text, _ = await cm._load_related_memories("u1", "ws1", query="", max_entries=5)

        assert "年度会员到年底" in user_text


class TestArchivedRevivalAndCalibration:
    """命中即复活（§9.5 P1）+ 相似度分布标定日志（§9.4）。"""

    _QUERY = "用户喜欢喝咖啡"

    def _archived(self) -> dict:
        return {
            "key": "a1",
            "type": "fact",
            "value": self._QUERY,
            "scope": "user",
            "importance": 3,
            "weight": 3,
            "status": "archived",
            "invalidated_at": _ts(9),
            "invalidate_reason": "decayed",
            "ts": _ts(0),
        }

    def _cm(self, entries: list[dict]) -> tuple[ContextManager, MemoryStore, MagicMock]:
        storage = _storage()
        store = MemoryStore()
        store.load_index("u1", entries)
        storage.get_user_memory = AsyncMock(return_value=entries)
        storage.patch_memory_entries = AsyncMock(return_value=len(entries))
        cm = ContextManager(storage_manager=storage, memory_store=store)
        return cm, store, storage

    @pytest.mark.asyncio
    async def test_hit_revives_archived_entry(self):
        """归档条目被 query 命中（≥ τ_hit）→ 复活为 active，且本轮即可检索。"""
        archived = self._archived()
        revived = {**archived, "status": "active", "invalidated_at": "", "invalidate_reason": ""}
        cm, _, storage = self._cm([archived])
        # 第二次读库 = 复活已落盘后的状态
        storage.get_user_memory = AsyncMock(side_effect=[[archived], [revived]])

        text = await cm._load_user_memories("u1", query=self._QUERY)

        patches = storage.patch_memory_entries.await_args.args[0]
        assert [p["key"] for p in patches] == ["a1"]
        assert patches[0]["status"] == "active"
        assert patches[0]["invalidated_at"] == ""
        assert patches[0]["invalidate_reason"] == ""
        assert text.startswith("用户记忆:")
        assert self._QUERY in text  # 复活后本轮就参与检索

    @pytest.mark.asyncio
    async def test_weak_match_keeps_archived(self):
        """达不到 τ_hit 就不复活（归档层继续躺着，不做无谓写回）。"""
        cm, _, storage = self._cm([self._archived()])

        text = await cm._load_user_memories("u1", query="帮我写一个正则表达式")

        assert storage.patch_memory_entries.await_count == 0
        assert text == ""

    @pytest.mark.asyncio
    async def test_switch_off_disables_revival(self):
        """`memory_revive_on_hit=False` 时彻底不复活（kill switch）。"""
        cm, _, storage = self._cm([self._archived()])
        cm._config = CompressionConfig(memory_revive_on_hit=False)

        await cm._load_user_memories("u1", query=self._QUERY)

        assert storage.patch_memory_entries.await_count == 0

    @pytest.mark.asyncio
    async def test_logs_similarity_distribution(self, caplog):
        """记录相似度分布（τ_recall / τ_hit 标定用，一行一条）。"""
        entries = [
            {"key": "k1", "type": "fact", "value": self._QUERY, "scope": "user",
             "importance": 3, "weight": 3, "status": "active", "ts": _ts(0)},
        ]
        cm, _, _ = self._cm(entries)

        with caplog.at_level(
            logging.INFO, logger="crescent.capability.context.parts.memory_formatter"
        ):
            await cm._load_user_memories("u1", query=self._QUERY)

        lines = [r.getMessage() for r in caplog.records if "相似度分布" in r.getMessage()]
        assert lines, "未记录相似度分布"
        assert "label=用户记忆" in lines[0]
        assert "dense=0" in lines[0]  # 无 embedding → 词面兜底
        assert "tau_hit=0.60" in lines[0]


class TestFoldSession:
    """S0 折叠：form 分段写多条记录 + 游标原子性 + ① 冻结 + 缓存失效。"""

    def _plan(self) -> ContextPlan:
        units = (
            [_unit("t1", 0, text="闲聊内容")]
            + [_unit("t2", i, text="重任务过程") for i in range(3)]
            + [_unit("t_cur", 0, text="当前")]
        )
        plan = ContextPlan(
            units=units,
            fold_candidates=units[:4],
            task_facts={"t1": {}, "t2": {}},
            fold_records=[FoldRecord(id=1, coverage={"from": {"task_id": "t0", "loop_index": 0},
                                                      "to": {"task_id": "t0", "loop_index": 0}},
                                     text="旧记录")],
        )
        return plan

    def _context(self, plan: ContextPlan) -> AssembledContext:
        return AssembledContext(messages=[], token_estimate=90000, plan=plan)

    @pytest.mark.asyncio
    async def test_fold_segments_records_and_advances_cursor(self):
        storage = _storage()
        strat, _, cm = _strategy(storage=storage, llm_text="摘要正文")
        cm.get_task_total_loops = AsyncMock(side_effect=lambda tid, ws: {"t1": 1, "t2": 4}[tid])
        cm.invalidate_cache = MagicMock()
        task = _task(loops=1)

        result = await strat._fold_session(self._context(self._plan()), task)

        assert result is not None
        assert result.rebuilt_required is True
        assert "s0_fold" in result.compress_stages
        storage.write_fold_records.assert_awaited_once()
        written = storage.write_fold_records.await_args.args[1]
        # 旧记录被 merge 保留 + 两段新记录（chat 段 / process 段）
        assert [r["id"] for r in written] == [1, 2, 3]
        assert written[-1]["coverage"]["from"]["task_id"] == "t2"
        assert written[-1]["text"] == "摘要正文"
        updates = storage.update_session_context_state.await_args.args[1]
        assert updates["cursor"]["task_id"] == "t_cur"  # 游标 = 首个未折叠 unit（保留窗起点）
        assert updates["history_memory"] == []
        cm.invalidate_cache.assert_called_once_with(task.task_id)

    @pytest.mark.asyncio
    async def test_llm_failure_keeps_old_cursor(self):
        storage = _storage()
        strat, _, cm = _strategy(storage=storage, llm_text="")
        cm.get_task_total_loops = AsyncMock(side_effect=lambda tid, ws: {"t1": 1, "t2": 4}[tid])
        result = await strat._fold_session(self._context(self._plan()), _task(loops=1))
        assert result is None
        storage.write_fold_records.assert_not_awaited()
        storage.update_session_context_state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_storage_or_task_returns_none(self):
        strat, _, _ = _strategy()
        assert await strat._fold_session(self._context(self._plan()), None) is None

    @pytest.mark.asyncio
    async def test_history_memory_write_failure_keeps_fold(self):
        storage = _storage()
        strat, _, cm = _strategy(storage=storage)
        cm.get_task_total_loops = AsyncMock(side_effect=lambda tid, ws: {"t1": 1, "t2": 4}[tid])
        cm.invalidate_cache = MagicMock()
        strat._collect_history_memory = AsyncMock(side_effect=RuntimeError("记忆文件坏了"))
        result = await strat._fold_session(self._context(self._plan()), _task(loops=1))
        assert result is not None
        updates = storage.update_session_context_state.await_args.args[1]
        assert "history_memory" not in updates  # 绝不用空列表覆盖已冻结的 ①


class TestLoadHistoryMemory:
    """① 读取（供 ⑥ 排除集使用）。"""

    @pytest.mark.asyncio
    async def test_returns_frozen_entries(self):
        storage = _storage()
        storage.read_session_context_state = AsyncMock(
            return_value={"history_memory": [{"key": "k1"}, "坏数据"]}
        )
        strat, _, cm = _strategy(storage=storage)
        assert await cm.load_history_memory(_task()) == [{"key": "k1"}]

    @pytest.mark.asyncio
    async def test_missing_session_returns_empty(self):
        strat, _, cm = _strategy()
        assert await cm.load_history_memory(_task(session_id="")) == []


class TestReviewFixes:
    """提交审查后的修复：① 冻结快照过滤（P1）与二次 build 记账抑制（P2）。"""

    def test_render_history_memory_filters_dead_and_expired(self):
        """① 是折叠时冻结的快照，渲染前必须按状态 + 时效过滤（否则死数据一直注入）。"""
        _, _, cm = _strategy()
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

        message = cm.render_history_memory(
            [
                {"key": "k_live", "type": "fact", "value": "还在用"},
                {"key": "k_archived", "type": "fact", "value": "已归档", "status": "archived"},
                {"key": "k_deleted", "type": "fact", "value": "已删除", "status": "deleted"},
                {"key": "k_legacy", "type": "fact", "value": "旧数据", "active": False},
                {"key": "k_expired", "type": "fact", "value": "过期了", "valid_until": yesterday},
                {"key": "k_valid", "type": "fact", "value": "期限内", "valid_until": tomorrow},
            ]
        )

        assert message is not None
        assert "还在用" in message.content
        assert "期限内" in message.content
        for dead in ("已归档", "已删除", "旧数据", "过期了"):
            assert dead not in message.content

    def test_render_history_memory_returns_none_when_all_filtered(self):
        _, _, cm = _strategy()

        assert cm.render_history_memory([{"key": "k", "value": "x", "status": "archived"}]) is None

    @pytest.mark.asyncio
    async def test_suppress_memory_round_skips_accounting(self):
        """审查 P2：S0 折叠后的二次 build 不能再记一轮曝光。"""
        _, storage, cm = _strategy()

        cm.suppress_memory_round(True)
        await cm._record_memory_round("u1", "", ["k1"])
        storage.record_memory_round.assert_not_awaited()

        cm.suppress_memory_round(False)
        await cm._record_memory_round("u1", "", ["k1"])
        storage.record_memory_round.assert_awaited_once()


class TestUserMemoryVisibilityGating:
    """工作区不可见用户级记忆时，注入链路不能带出全局记忆（配置说明 §4.6）。

    不可见口径要同时覆盖三条：task 单段注入、chat 合并召回、增量记忆快照；
    且不可见的池子不能白读、不能记账（曝光记账会影响归档节奏）。
    """

    def _cm(self, *, visible: bool) -> tuple[ContextManager, MagicMock]:
        storage = _storage()
        storage.get_workspace = AsyncMock(return_value={"user_memory_visible": visible})
        store = MemoryStore()
        store.load_index(
            "u1",
            [
                {"key": "u1", "type": "preference", "value": "喜欢咖啡", "scope": "user",
                 "importance": 5, "active": True, "ts": _ts(0)},
            ],
        )
        store.load_index(
            "u1:ws1",
            [
                {"key": "w1", "type": "project_fact", "value": "项目在 D 盘", "scope": "workspace",
                 "importance": 4, "active": True, "ts": _ts(1)},
            ],
        )
        return ContextManager(storage_manager=storage, memory_store=store), storage

    @pytest.mark.asyncio
    async def test_task_segment_skipped_when_invisible(self):
        cm, storage = self._cm(visible=False)
        assert await cm._load_user_memories("u1", query="喜欢", workspace_id="ws1") == ""
        storage.record_memory_round.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_task_segment_kept_when_visible(self):
        cm, storage = self._cm(visible=True)
        text = await cm._load_user_memories("u1", query="喜欢", workspace_id="ws1")
        assert "喜欢咖啡" in text
        assert storage.record_memory_round.await_args.args[-1] == "user"

    @pytest.mark.asyncio
    async def test_merged_recall_only_workspace_pool_when_invisible(self):
        cm, storage = self._cm(visible=False)
        user_text, ws_text = await cm._load_related_memories(
            "u1", "ws1", query="", max_entries=5
        )
        assert user_text == ""
        assert "项目在 D 盘" in ws_text
        assert "喜欢咖啡" not in ws_text
        # 只记一轮，且只记工作区级
        assert storage.record_memory_round.await_count == 1
        assert storage.record_memory_round.await_args.args[-1] == "workspace"

    @pytest.mark.asyncio
    async def test_merged_recall_merges_both_pools_when_visible(self):
        cm, _ = self._cm(visible=True)
        user_text, ws_text = await cm._load_related_memories(
            "u1", "ws1", query="", max_entries=5
        )
        assert "喜欢咖啡" in user_text
        assert "项目在 D 盘" in ws_text

    @pytest.mark.asyncio
    async def test_stable_context_task_path_drops_user_segment(self):
        """走到真实 `_load_user_memories`：task 模式（related_memory_n=0）。"""
        cm, _ = self._cm(visible=False)
        cm._load_workspace_persona = AsyncMock(return_value="人设")
        cm._load_workspace_config = AsyncMock(return_value={})
        cm._resolve_stable_tools = AsyncMock(return_value=("", [], [], ""))

        stable = await cm._build_stable_context(_task(), related_memory_n=0)

        assert stable.user_memory_text == ""
        assert "项目在 D 盘" in stable.workspace_memory_text

    @pytest.mark.asyncio
    async def test_stable_context_task_path_keeps_user_segment_when_visible(self):
        cm, _ = self._cm(visible=True)
        cm._load_workspace_persona = AsyncMock(return_value="人设")
        cm._load_workspace_config = AsyncMock(return_value={})
        cm._resolve_stable_tools = AsyncMock(return_value=("", [], [], ""))

        stable = await cm._build_stable_context(_task(), related_memory_n=0)

        assert "喜欢咖啡" in stable.user_memory_text

    def test_incremental_entries_read_workspace_pool(self):
        """增量记忆：不可见工作区只读工作区级池（不泄漏全局记忆）。"""
        store = MemoryStore()
        store.load_index(
            "u1",
            [{"key": "u1", "type": "preference", "value": "全局偏好",
              "scope": "user", "active": True, "ts": _ts(0)}],
        )
        store.load_index(
            "u1:ws1",
            [{"key": "w1", "type": "project_fact", "value": "工作区事实",
              "scope": "workspace", "active": True, "ts": _ts(1)}],
        )
        store.mark_modified()

        entries = store.get_new_entries_since(0, "u1", "ws1")
        assert [e.value for e in entries] == ["工作区事实"]

        entries_all = store.get_new_entries_since(0, "u1")
        assert "全局偏好" in [e.value for e in entries_all]

    def _history_plan(self) -> ContextPlan:
        units = [_unit("t1", 0), _unit("t2", 0), _unit("t_cur", 0)]
        return ContextPlan(
            units=units,
            fold_candidates=units[:1],
            task_facts={"t1": {}, "t2": {}},
        )

    @pytest.mark.asyncio
    async def test_chat_history_memory_skips_user_pool_when_invisible(self):
        """chat 模式 ① 历史记忆：不可见工作区连用户记忆池都不读。"""
        storage = _storage()
        storage.get_workspace = AsyncMock(return_value={"user_memory_visible": False})
        storage.get_user_memory = AsyncMock(
            return_value=[_entry("k_user", ts=1, tasks=("t1",))]
        )
        storage.get_workspace_memory = AsyncMock(
            return_value=[_entry("k_ws", ts=5, tasks=("t1",))]
        )
        strat, _, _ = _strategy(storage=storage)
        plan = self._history_plan()

        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)

        assert [e["key"] for e in picked] == ["k_ws"]
        storage.get_user_memory.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_chat_history_memory_keeps_user_pool_when_visible(self):
        storage = _storage()
        storage.get_workspace = AsyncMock(return_value={"user_memory_visible": True})
        storage.get_user_memory = AsyncMock(
            return_value=[_entry("k_user", ts=1, tasks=("t1",))]
        )
        storage.get_workspace_memory = AsyncMock(
            return_value=[_entry("k_ws", ts=5, tasks=("t1",))]
        )
        strat, _, _ = _strategy(storage=storage)
        plan = self._history_plan()

        picked = await strat._collect_history_memory(_task(), plan, plan.fold_candidates)

        assert [e["key"] for e in picked] == ["k_ws", "k_user"]

