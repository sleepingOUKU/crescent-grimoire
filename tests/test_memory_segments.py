"""记忆提取分段（segments.py）单元测试。

覆盖 docs §3.4 方案 B 的三条封口规则与「不劈开运行中任务」约束：
  - 派生：连续同 task_id 归一个任务区间，孤立行并入当前/下一个任务
  - 间隔封口：相邻任务间隔超阈值即切段（回溯判定）
  - 顶格封口：任务数/消息数达上限立即封口，不等下一个任务
  - 静默封口：开放尾按最后一个可安全封口的任务截断
  - 端到端：ABC 三条消息三个任务在静默窗内被攒成一段，只调一次 LLM
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.capability.context.memory_extractor import MemoryExtractor
from crescent.capability.context.segments import (
    Segment,
    SegmentPolicy,
    TaskRun,
    derive_task_runs,
    pack_segments,
    sealable_tail,
)

# ── fixtures ────────────────────────────────────────────────────────────────

_T0 = "2026-10-20T10:00:00"
_T1 = "2026-10-20T10:01:00"
_T2 = "2026-10-20T10:02:00"


def _user(line: int, ts: str, task_id: str = "") -> tuple[int, dict]:
    return (line, {"role": "user", "content": f"q-{line}", "ts": ts, "task_id": task_id})


def _result(line: int, ts: str, task_id: str = "") -> tuple[int, dict]:
    return (
        line,
        {
            "role": "assistant",
            "type": "task_result",
            "description": f"d-{line}",
            "result": f"a-{line}",
            "ts": ts,
            "task_id": task_id,
        },
    )


def _task(start: int, task_id: str, ts: str, *, complete: bool = True) -> list[tuple[int, dict]]:
    rows = [_user(start, ts, task_id)]
    if complete:
        rows.append(_result(start + 1, ts, task_id))
    return rows


def _run(
    task_id: str,
    start_line: int,
    end_line: int,
    *,
    start_ts: float = 0.0,
    end_ts: float = 0.0,
    complete: bool = True,
) -> TaskRun:
    return TaskRun(
        task_id=task_id,
        start_line=start_line,
        end_line=end_line,
        start_ts=start_ts,
        end_ts=end_ts,
        complete=complete,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# 派生：消息行 → 任务区间
# ═══════════════════════════════════════════════════════════════════════════════


class TestDeriveTaskRuns:
    def test_groups_consecutive_rows_by_task_id(self) -> None:
        records = _task(0, "t1", _T0) + _task(2, "t2", _T1)
        runs = derive_task_runs(records)
        assert [r.task_id for r in runs] == ["t1", "t2"]
        assert (runs[0].start_line, runs[0].end_line) == (0, 1)
        assert (runs[1].start_line, runs[1].end_line) == (2, 3)
        assert all(r.complete for r in runs)

    def test_rows_without_task_id_attach_to_current_run(self) -> None:
        records = _task(0, "t1", _T0) + [
            (2, {"role": "intervention", "content": "停一下", "ts": "2026-10-20T10:00:30"})
        ]
        runs = derive_task_runs(records)
        assert len(runs) == 1
        assert runs[0].end_line == 2  # 干预行并入同一任务，不把段切开

    def test_leading_orphan_rows_attach_to_next_run(self) -> None:
        records = [(0, {"role": "system", "type": "system", "content": "sys"})] + _task(
            1, "t1", _T0
        )
        runs = derive_task_runs(records)
        assert len(runs) == 1
        assert runs[0].start_line == 0

    def test_legacy_session_without_task_id_degrades_to_one_run(self) -> None:
        records = [_user(0, _T0), _user(1, _T1)]
        runs = derive_task_runs(records)
        assert len(runs) == 1
        assert runs[0].task_id == ""
        assert (runs[0].start_line, runs[0].end_line) == (0, 1)

    def test_incomplete_task_only_has_user_row(self) -> None:
        runs = derive_task_runs(_task(0, "t1", _T0, complete=False))
        assert len(runs) == 1
        assert runs[0].complete is False


# ═══════════════════════════════════════════════════════════════════════════════
# 封口规则
# ═══════════════════════════════════════════════════════════════════════════════


class TestPackSegments:
    def test_gap_splits_and_last_stays_open(self) -> None:
        runs = [
            _run("t1", 0, 1, start_ts=1_000.0, end_ts=1_010.0),
            # 间隔 2 小时（> 30 分钟）
            _run("t2", 2, 3, start_ts=8_200.0, end_ts=8_210.0),
        ]
        closed, open_runs = pack_segments(runs, SegmentPolicy())
        assert [s.task_ids for s in closed] == [("t1",)]
        assert [r.task_id for r in open_runs] == ["t2"]

    def test_close_at_task_limit_without_next_task(self) -> None:
        """顶格立即封口：2 个任务即封，不等第 3 个任务到来。"""
        runs = [
            _run("t1", 0, 1, start_ts=100.0, end_ts=110.0),
            _run("t2", 2, 3, start_ts=120.0, end_ts=130.0),
        ]
        closed, open_runs = pack_segments(runs, SegmentPolicy(max_tasks=2))
        assert [s.task_ids for s in closed] == [("t1", "t2")]
        assert open_runs == []

    def test_close_at_message_limit(self) -> None:
        runs = [
            _run("t1", 0, 2, start_ts=100.0, end_ts=110.0),  # 3 条
            _run("t2", 3, 5, start_ts=120.0, end_ts=130.0),  # 3 条
        ]
        closed, open_runs = pack_segments(runs, SegmentPolicy(max_messages=5))
        assert [s.task_ids for s in closed] == [("t1",)]
        assert [r.task_id for r in open_runs] == ["t2"]

    def test_quick_tasks_accumulate_into_one_segment(self) -> None:
        """连发 ABC 三个任务（间隔 1 分钟）→ 仍是一个开放段（不提前切）。"""
        runs = [
            _run("A", 0, 1, start_ts=100.0, end_ts=110.0),
            _run("B", 2, 3, start_ts=170.0, end_ts=180.0),
            _run("C", 4, 5, start_ts=240.0, end_ts=250.0),
        ]
        closed, open_runs = pack_segments(runs, SegmentPolicy())
        assert closed == []
        assert [r.task_id for r in open_runs] == ["A", "B", "C"]

    def test_missing_timestamps_do_not_split_by_gap(self) -> None:
        """无时间戳时不按间隔切（否则老数据每行都成一段）。"""
        runs = [_run("t1", 0, 1), _run("t2", 2, 3)]
        closed, open_runs = pack_segments(runs, SegmentPolicy())
        assert closed == []
        assert len(open_runs) == 2


class TestSealableTail:
    def test_running_task_is_never_split(self) -> None:
        runs = [
            _run("t1", 0, 1, start_ts=1_000.0, end_ts=1_010.0),
            _run("t2", 2, 3, start_ts=1_020.0, complete=False),  # 还在跑
        ]
        tail = sealable_tail(runs, now_ts=1_030.0, grace_minutes=30)
        assert tail is not None
        assert tail.task_ids == ("t1",)
        assert tail.end_line == 1

    def test_all_running_means_no_seal(self) -> None:
        runs = [_run("t1", 0, 1, start_ts=1_000.0, complete=False)]
        assert sealable_tail(runs, now_ts=1_030.0, grace_minutes=30) is None

    def test_stale_running_task_is_sealed_after_grace(self) -> None:
        """失败任务不写终态行：超过宽限期就封口，防游标卡死。"""
        runs = [_run("t1", 0, 1, start_ts=1_000.0, complete=False)]
        tail = sealable_tail(runs, now_ts=1_000.0 + 31 * 60, grace_minutes=30)
        assert tail is not None
        assert tail.task_ids == ("t1",)

    def test_complete_tail_is_sealed(self) -> None:
        runs = [_run("t1", 0, 1, start_ts=1_000.0, end_ts=1_010.0)]
        tail = sealable_tail(runs, now_ts=1_020.0, grace_minutes=30)
        assert tail is not None
        assert tail == Segment(
            task_ids=("t1",), start_line=0, end_line=1, start_ts=1_000.0, end_ts=1_010.0
        )


# ═══════════════════════════════════════════════════════════════════════════════
# 端到端：ABC 三个碎任务只提取一次
# ═══════════════════════════════════════════════════════════════════════════════


def _make_extractor(llm_response: str = "[]") -> tuple[MemoryExtractor, MagicMock, MagicMock]:
    llm = MagicMock()
    llm.chat = AsyncMock(return_value=llm_response)

    storage = MagicMock()
    storage.load_session_cursor = AsyncMock(return_value={})
    storage.get_messages_from_indexed = AsyncMock(return_value=[])
    storage.save_session_cursor = AsyncMock()
    storage.append_memory_entry = AsyncMock()
    storage.get_workspace = AsyncMock(return_value={"user_memory_visible": True})
    storage.read_session_context_state = AsyncMock(return_value={})
    storage.get_session_message_count = AsyncMock(return_value=0)

    memory_store = MagicMock()
    memory_store.get_user_memories.return_value = []
    memory_store.get_workspace_memories.return_value = []
    memory_store.invalidate = MagicMock()
    memory_store.mark_modified = MagicMock()

    event_bus = MagicMock()
    event_bus.subscribe = MagicMock()
    event_bus.publish = AsyncMock()

    extractor = MemoryExtractor(
        llm_engine=llm,
        storage_manager=storage,
        memory_store=memory_store,
        event_bus=event_bus,
        config={"segment_gap_minutes": 30, "segment_max_tasks": 10},
    )
    return extractor, llm, storage


class TestFragmentedTasksEndToEnd:
    @pytest.mark.asyncio
    async def test_three_quick_tasks_extracted_once_on_idle(self) -> None:
        """ABC 三条消息 = 3 个任务，间隔 1 分钟：静默封口时只调一次 LLM。"""
        extractor, llm, storage = _make_extractor()
        storage.get_messages_from_indexed.return_value = (
            _task(0, "tA", _T0) + _task(2, "tB", _T1) + _task(4, "tC", _T2)
        )

        # 任务结束（未静默）：不应产生任何提取
        await extractor._extract_session("s1", "u1", "ws1", seal_open=False)
        llm.chat.assert_not_called()

        # 静默钟到期：三个任务攒成一段，一次调用覆盖全部
        await extractor._extract_session("s1", "u1", "ws1", seal_open=True)
        assert llm.chat.await_count == 1
        user_content = llm.chat.await_args.args[0][1].content
        for marker in ("q-0", "q-2", "q-4"):
            assert marker in user_content
        assert storage.save_session_cursor.call_args.args[1]["last_scanned_msg_index"] == 6

    @pytest.mark.asyncio
    async def test_gap_exceeded_consumed_immediately(self) -> None:
        """间隔超过 30 分钟：旧段在下一个任务结束时就能立刻消费。"""
        extractor, llm, storage = _make_extractor()
        storage.get_messages_from_indexed.return_value = _task(
            0, "t1", "2026-10-20T08:00:00"
        ) + _task(2, "t2", "2026-10-20T09:00:00")
        await extractor._extract_session("s1", "u1", "ws1", seal_open=False)
        assert llm.chat.await_count == 1
        assert storage.save_session_cursor.call_args.args[1]["last_scanned_msg_index"] == 2


# ═══════════════════════════════════════════════════════════════════════════════
# 与压缩机制的配合
#
# 折叠只写 fold_records + context_state.json::cursor.msg_line，session_messages.jsonl
# 保持 append-only（唯一截断点是 /clear 与删除会话）——所以不会丢数据；风险只有
# 「可见性窗口」：被折的那段只剩折叠摘要，细节要等提取落库才对模型可见。
# ═══════════════════════════════════════════════════════════════════════════════


def _capture_guarded(extractor: MemoryExtractor) -> list[bool]:
    """把 _guarded_extract 替换为记录 seal_open 的桩，返回记录列表。"""
    calls: list[bool] = []

    async def fake_guarded(session_id, user_id, workspace_id, *, seal_open=False) -> None:
        calls.append(seal_open)

    extractor._guarded_extract = fake_guarded  # type: ignore[method-assign]
    return calls


class TestCompressionCoupling:
    @pytest.mark.asyncio
    async def test_fold_boundary_beyond_cursor_seals_immediately(self) -> None:
        """折叠已把这段移出可见范围 → 不挂静默钟，立刻封口提取。"""
        extractor, _, storage = _make_extractor()
        storage.read_session_context_state = AsyncMock(
            return_value={"cursor": {"msg_line": 2}}
        )
        calls = _capture_guarded(extractor)

        await extractor._on_task_end(
            {"session_id": "s1", "user_id": "u1", "workspace_id": "ws1"}
        )
        await asyncio.sleep(0.01)

        assert calls == [True]
        assert "s1" not in extractor._pending_tasks

    @pytest.mark.asyncio
    async def test_no_fold_waits_for_idle_seal(self) -> None:
        """没有折叠（或折叠边界在游标之后）时保持原策略：只消费已封口段 + 挂静默钟。"""
        extractor, _, storage = _make_extractor()
        storage.read_session_context_state = AsyncMock(return_value={})
        calls = _capture_guarded(extractor)

        await extractor._on_task_end(
            {"session_id": "s1", "user_id": "u1", "workspace_id": "ws1"}
        )
        await asyncio.sleep(0.01)

        assert calls == [False]
        assert "s1" in extractor._pending_tasks
        extractor._cancel_pending("s1")

    @pytest.mark.asyncio
    async def test_fold_behind_cursor_does_not_force_seal(self) -> None:
        """记忆游标已经越过折叠边界 + 宽大于 0：不算漏提取，照常等静默。"""
        extractor, _, storage = _make_extractor()
        storage.load_session_cursor = AsyncMock(return_value={"last_scanned_msg_index": 10})
        storage.read_session_context_state = AsyncMock(
            return_value={"cursor": {"msg_line": 5}}
        )
        calls = _capture_guarded(extractor)

        await extractor._on_task_end(
            {"session_id": "s1", "user_id": "u1", "workspace_id": "ws1"}
        )
        await asyncio.sleep(0.01)

        assert calls == [False]
        extractor._cancel_pending("s1")

    @pytest.mark.asyncio
    async def test_cursor_beyond_file_resets_and_reextracts(self) -> None:
        """游标越界（文件被截断）时重置为 0 重提，不能静默跳过。"""
        extractor, llm, storage = _make_extractor()
        storage.load_session_cursor = AsyncMock(return_value={"last_scanned_msg_index": 99})
        storage.get_session_message_count = AsyncMock(return_value=2)
        storage.get_messages_from_indexed.return_value = _task(0, "tA", _T0)

        await extractor._extract_session("s1", "u1", "ws1", seal_open=True)

        assert llm.chat.await_count == 1
        assert storage.save_session_cursor.call_args.args[1]["last_scanned_msg_index"] == 2
