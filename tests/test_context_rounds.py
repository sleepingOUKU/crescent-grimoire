"""Round 分区（chat 模式）纯函数 + 存储往返。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from crescent.capability.context.rounds import (
    RoundSpan,
    TaskSpan,
    merge_round_records,
    pack_rounds,
    parse_ts,
    protected_task_ids,
    select_protected_rounds,
    spans_from_turns,
)

_BASE = datetime(2026, 10, 10, 12, 0, 0)


def _ts(minutes: float) -> str:
    return (_BASE + timedelta(minutes=minutes)).isoformat()


def _span(task_id: str, start: float, end: float) -> TaskSpan:
    return TaskSpan(
        task_id=task_id,
        start_ts=parse_ts(_ts(start)),
        end_ts=parse_ts(_ts(end)),
    )


class TestParseTs:
    def test_iso_round_trip(self):
        assert parse_ts(_ts(0)) == _BASE.timestamp()

    def test_empty_and_invalid_fall_back_to_zero(self):
        assert parse_ts("") == 0.0
        assert parse_ts(None) == 0.0
        assert parse_ts("坏数据") == 0.0

    def test_numeric_passthrough(self):
        assert parse_ts(12) == 12.0
        assert parse_ts(1.5) == 1.5


class TestSpansFromTurns:
    def test_turns_plus_current_task_in_order(self):
        turns = [
            {
                "task_id": "t1",
                "created_at": _ts(0),
                "finished_at": _ts(2),
                "workspace_id": "ws1",
            },
            {"task_id": "t2", "created_at": _ts(3), "finished_at": _ts(5)},
        ]
        spans = spans_from_turns(turns, current_task_id="t3", current_start=_ts(6))
        assert [s.task_id for s in spans] == ["t1", "t2", "t3"]
        assert spans[0].start_ts == _BASE.timestamp()
        assert spans[-1].start_ts == parse_ts(_ts(6))
        assert spans[-1].end_ts == 0.0

    def test_missing_finished_at_degrades_to_start(self):
        spans = spans_from_turns([{"task_id": "t1", "created_at": _ts(4)}])
        assert spans[0].end == parse_ts(_ts(4))

    def test_rows_without_task_id_are_skipped(self):
        assert spans_from_turns([{"created_at": _ts(0)}, {"task_id": "", "created_at": _ts(1)}]) == []


class TestPackRounds:
    def test_gap_closes_previous_group(self):
        spans = [_span("t1", 0, 3), _span("t2", 5, 8), _span("t3", 9, 12), _span("t4", 60, 63)]
        closed, open_round = pack_rounds(spans, gap_minutes=30, max_tasks=10)
        assert [r.task_ids for r in closed] == [("t1", "t2", "t3")]
        assert closed[0].closed is True
        assert open_round is not None and open_round.task_ids == ("t4",)
        assert open_round.closed is False

    def test_max_tasks_closes_even_without_gap(self):
        spans = [_span(f"t{i}", i * 2, i * 2 + 1) for i in range(1, 6)]
        closed, open_round = pack_rounds(spans, gap_minutes=30, max_tasks=2)
        assert [r.task_ids for r in closed] == [("t1", "t2"), ("t3", "t4")]
        assert open_round is not None and open_round.task_ids == ("t5",)

    def test_gap_uses_previous_end_to_next_start(self):
        """尾-起：一个拖了很久的任务之后，即使下一个任务紧跟仍按完成时间算。"""
        spans = [_span("t1", 0, 40), _span("t2", 45, 46)]
        closed, open_round = pack_rounds(spans, gap_minutes=30, max_tasks=10)
        assert closed == []
        assert open_round is not None and open_round.task_ids == ("t1", "t2")

    def test_incremental_anchor_is_prefix_stable(self):
        spans = [_span(f"t{i}", i * 2, i * 2 + 1) for i in range(1, 8)]
        full_closed, _ = pack_rounds(spans, gap_minutes=30, max_tasks=2)
        assert [r.task_ids for r in full_closed] == [("t1", "t2"), ("t3", "t4"), ("t5", "t6")]

        closed, open_round = pack_rounds(spans, gap_minutes=30, max_tasks=2, start_after="t4")
        assert [r.task_ids for r in closed] == [("t5", "t6")]
        assert open_round is not None and open_round.task_ids == ("t7",)

    def test_anchor_not_found_restarts_from_stream_start(self):
        spans = [_span(f"t{i}", i * 2, i * 2 + 1) for i in range(1, 4)]
        expected = pack_rounds(spans, gap_minutes=30, max_tasks=2)
        got = pack_rounds(spans, gap_minutes=30, max_tasks=2, start_after="gone")
        assert [r.task_ids for r in got[0]] == [r.task_ids for r in expected[0]]
        assert got[1] is not None and expected[1] is not None
        assert got[1].task_ids == expected[1].task_ids

    def test_base_index_and_indices_are_monotonic(self):
        spans = [_span(f"t{i}", i * 2, i * 2 + 1) for i in range(1, 6)]
        closed, open_round = pack_rounds(spans, gap_minutes=30, max_tasks=2, base_index=7)
        assert [r.index for r in closed] == [7, 8]
        assert open_round is not None and open_round.index == 9

    def test_empty_and_single(self):
        assert pack_rounds([], gap_minutes=30, max_tasks=10) == ([], None)
        closed, open_round = pack_rounds([_span("t1", 0, 1)], gap_minutes=30, max_tasks=10)
        assert closed == [] and open_round is not None


class TestSelectProtectedRounds:
    @staticmethod
    def _rounds(count: int) -> list[RoundSpan]:
        return [
            RoundSpan(index=i, task_ids=(f"t{i}",), closed=i < count - 1)
            for i in range(count)
        ]

    def test_count_limit_keeps_newest_rounds(self):
        spans = self._rounds(4)  # 最后一个为开放组
        selected = select_protected_rounds(spans[:-1], spans[-1], keep_recent_rounds=2)
        assert [r.index for r in selected] == [2, 3]

    def test_token_limit_stops_early(self):
        spans = self._rounds(4)
        selected = select_protected_rounds(
            spans[:-1],
            spans[-1],
            keep_recent_rounds=10,
            round_tokens={0: 100, 1: 100, 2: 100, 3: 100},
            keep_recent_tokens=250,
        )
        assert [r.index for r in selected] == [2, 3]

    def test_at_least_one_round_survives_any_cap(self):
        spans = self._rounds(3)
        selected = select_protected_rounds(
            spans[:-1],
            spans[-1],
            keep_recent_rounds=1,
            round_tokens={0: 10, 1: 10, 2: 99999},
            keep_recent_tokens=100,
        )
        assert [r.index for r in selected] == [2]

    def test_open_round_alone_and_empty(self):
        open_round = RoundSpan(index=0, task_ids=("t1",), closed=False)
        assert select_protected_rounds([], open_round, keep_recent_rounds=5) == [open_round]
        assert select_protected_rounds([], None, keep_recent_rounds=5) == []

    def test_closed_only_uses_most_recent(self):
        spans = self._rounds(3)
        selected = select_protected_rounds(spans, None, keep_recent_rounds=2)
        assert [r.index for r in selected] == [1, 2]

    def test_protected_task_ids_flattens_rounds(self):
        spans = [
            RoundSpan(index=0, task_ids=("t1", "t2")),
            RoundSpan(index=1, task_ids=("t3",), closed=False),
        ]
        assert protected_task_ids(spans) == {"t1", "t2", "t3"}


class TestRoundSpanRecords:
    def test_dict_round_trip(self):
        span = RoundSpan(index=3, task_ids=("t1", "t2"), closed=True)
        restored = RoundSpan.from_dict(span.to_dict())
        assert restored == span
        assert span.to_dict()["end_task_id"] == "t2"

    def test_from_dict_is_tolerant(self):
        assert RoundSpan.from_dict({}) == RoundSpan(index=0, task_ids=(), closed=True)
        span = RoundSpan.from_dict({"index": "x", "task_ids": ["t1", None], "closed": False})
        assert span.index == 0 and span.task_ids == ("t1",) and span.closed is False

    def test_merge_dedupes_by_end_task_and_renumbers(self):
        existing = [RoundSpan(index=0, task_ids=("t1", "t2")).to_dict()]
        merged = merge_round_records(
            existing,
            [RoundSpan(index=0, task_ids=("t1", "t2")), RoundSpan(index=1, task_ids=("t3",))],
        )
        assert [r.task_ids for r in merged] == [("t1", "t2"), ("t3",)]
        assert [r.index for r in merged] == [0, 1]

    def test_merge_skips_empty_records(self):
        merged = merge_round_records([{"task_ids": []}], [RoundSpan(index=0, task_ids=())])
        assert merged == []


class TestRoundsStorage:
    """rounds.jsonl 的存储往返（memory / file 两种后端）。"""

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
    async def test_append_and_read_in_order(self, storage):
        assert await storage.read_rounds("s1") == []
        await storage.append_round("s1", RoundSpan(index=0, task_ids=("t1", "t2")).to_dict())
        await storage.append_round("s1", RoundSpan(index=1, task_ids=("t3",)).to_dict())
        rows = await storage.read_rounds("s1")
        assert [r["task_ids"] for r in rows] == [["t1", "t2"], ["t3"]]
        assert rows[0]["end_task_id"] == "t2"

    @pytest.mark.asyncio
    async def test_clear_rounds(self, storage):
        await storage.append_round("s1", RoundSpan(index=0, task_ids=("t1",)).to_dict())
        await storage.clear_rounds("s1")
        assert await storage.read_rounds("s1") == []

    @pytest.mark.asyncio
    async def test_clear_session_messages_resets_rounds(self, storage):
        await storage.append_round("s1", RoundSpan(index=0, task_ids=("t1",)).to_dict())
        await storage.clear_session_messages("s1")
        assert await storage.read_rounds("s1") == []
