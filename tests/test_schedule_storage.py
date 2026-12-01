"""schedule 表（SQLite）与定时任务执行记录（JSONL）测试。

对应 2026-10-13 定案的两件事（见 docs/审查与方案/存储选型评估.md）：

- 调度配置从 ``data/schedules.json`` 迁到 SQLite ``schedule`` 表（旧文件读时迁移）；
- 执行记录独立成 ``data/schedule_runs/YYYY-MM-DD.jsonl``：一行 = 一次运行、
  按天翻滚、按 ``finished_at`` 倒序游标分页、保留 30 天。
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.execution.task_queue import QueueEntry, TaskQueue, _elapsed_ms
from crescent.models.schedule import ScheduledTask
from crescent.models.task import Task
from crescent.storage.file_stores import FileAppendStore, FileStateStore
from crescent.storage.storage_manager import StorageManager


@pytest.fixture
def storage(tmp_path: Path) -> StorageManager:
    """真实文件存储 + SQLite ``schedule`` 表（落 tmp_path/crescent.db）。"""
    return StorageManager(
        FileStateStore(str(tmp_path)),
        FileAppendStore(str(tmp_path)),
        base_dir=str(tmp_path),
    )


def _make_schedule(schedule_id: str = "sch-1", **kwargs) -> ScheduledTask:
    params = {
        "schedule_id": schedule_id,
        "user_id": "default",
        "name": "拿咖啡提醒",
        "task_type": "once",
        "instruction": "提醒用户：该去拿咖啡啦",
        "cron_expression": "0 15 * * *",
        "run_at": "2026-10-13T15:24:00",
        "max_runs": 1,
        "skill_name": "reminder",
        "enabled": True,
        "target_channel": "qq",
        "last_run": "2026-10-13T15:24:00",
        "next_run": "2026-10-13T15:24:00",
        "trigger_count": 1,
        "last_error": "",
        "metadata": {"source_hint": "手动创建"},
    }
    params.update(kwargs)
    return ScheduledTask(**params)


class TestScheduleTable:
    """调度配置存 SQLite ``schedule`` 表。"""

    @pytest.mark.asyncio
    async def test_roundtrip_all_fields(self, storage: StorageManager):
        """全字段往返无损（非列字段走 payload）。"""
        task = _make_schedule()
        await storage.save_scheduled_task(task)

        loaded = await storage.get_scheduled_tasks("")
        assert len(loaded) == 1
        assert asdict(loaded[0]) == asdict(task)

    @pytest.mark.asyncio
    async def test_upsert_replaces(self, storage: StorageManager):
        """同一 schedule_id 再保存是覆盖而不是追加。"""
        await storage.save_scheduled_task(_make_schedule())
        await storage.save_scheduled_task(_make_schedule(name="改名了", trigger_count=2))

        loaded = await storage.get_scheduled_tasks("")
        assert len(loaded) == 1
        assert loaded[0].name == "改名了"
        assert loaded[0].trigger_count == 2

    @pytest.mark.asyncio
    async def test_user_filter_and_delete(self, storage: StorageManager):
        await storage.save_scheduled_task(_make_schedule("s1", user_id="u1"))
        await storage.save_scheduled_task(_make_schedule("s2", user_id="u2"))

        assert len(await storage.get_scheduled_tasks("")) == 2
        assert [t.schedule_id for t in await storage.get_scheduled_tasks("u1")] == ["s1"]

        await storage.delete_scheduled_task("s1")
        assert [t.schedule_id for t in await storage.get_scheduled_tasks("")] == ["s2"]

    @pytest.mark.asyncio
    async def test_migrates_legacy_json(self, storage: StorageManager, tmp_path: Path):
        """旧 schedules.json 在首次读取时导入并删除。"""
        legacy = tmp_path / "schedules.json"
        legacy.write_text(
            json.dumps({"schedules": [asdict(_make_schedule("old-1"))]}, ensure_ascii=False),
            encoding="utf-8",
        )

        loaded = await storage.get_scheduled_tasks("")
        assert [t.schedule_id for t in loaded] == ["old-1"]
        assert loaded[0].name == "拿咖啡提醒"
        assert not legacy.exists()

        # 已经在新位置：再读一次仍然只有一条
        assert len(await storage.get_scheduled_tasks("")) == 1

    @pytest.mark.asyncio
    async def test_no_migration_when_table_not_empty(
        self, storage: StorageManager, tmp_path: Path
    ):
        """表已有数据时旧文件不再可信——避免被删掉的任务被旧文件复活。"""
        await storage.save_scheduled_task(_make_schedule("new-1"))
        legacy = tmp_path / "schedules.json"
        legacy.write_text(
            json.dumps({"schedules": [asdict(_make_schedule("zombie-1"))]}, ensure_ascii=False),
            encoding="utf-8",
        )

        loaded = await storage.get_scheduled_tasks("")
        assert [t.schedule_id for t in loaded] == ["new-1"]


class TestScheduleRuns:
    """执行记录：一行 = 一次运行，倒序游标分页。"""

    @staticmethod
    def _record(task_id: str, finished_at: str, schedule_id: str = "sch-1") -> dict:
        return {
            "schedule_id": schedule_id,
            "schedule_name": "拿咖啡提醒",
            "task_type": "once",
            "task_id": task_id,
            "status": "completed",
            "channel": "qq",
            "description": "提醒用户：该去拿咖啡啦",
            "triggered_at": finished_at,
            "finished_at": finished_at,
            "duration_ms": 1200,
        }

    @pytest.mark.asyncio
    async def test_desc_order_and_limit(self, storage: StorageManager):
        base = datetime.now() - timedelta(hours=3)
        for i in range(5):
            ts = (base + timedelta(minutes=i)).isoformat()
            await storage.record_schedule_run(self._record(f"t{i}", ts))

        runs = await storage.get_schedule_runs(limit=20)
        assert [r["task_id"] for r in runs] == ["t4", "t3", "t2", "t1", "t0"]

        assert [r["task_id"] for r in await storage.get_schedule_runs(limit=2)] == ["t4", "t3"]

    @pytest.mark.asyncio
    async def test_cursor_pagination(self, storage: StorageManager):
        base = datetime.now() - timedelta(hours=3)
        for i in range(5):
            ts = (base + timedelta(minutes=i)).isoformat()
            await storage.record_schedule_run(self._record(f"t{i}", ts))

        page1 = await storage.get_schedule_runs(limit=2)
        page2 = await storage.get_schedule_runs(limit=2, before=page1[-1]["finished_at"])

        assert [r["task_id"] for r in page1] == ["t4", "t3"]
        assert [r["task_id"] for r in page2] == ["t2", "t1"]

    @pytest.mark.asyncio
    async def test_filter_by_schedule_id(self, storage: StorageManager):
        now = datetime.now().isoformat()
        await storage.record_schedule_run(self._record("t1", now, schedule_id="sch-1"))
        await storage.record_schedule_run(self._record("t2", now, schedule_id="sch-2"))

        runs = await storage.get_schedule_runs(schedule_id="sch-2")
        assert [r["task_id"] for r in runs] == ["t2"]

    @pytest.mark.asyncio
    async def test_empty_returns_empty_list(self, storage: StorageManager):
        assert await storage.get_schedule_runs() == []

    @pytest.mark.asyncio
    async def test_retention_removes_expired_days(self, storage: StorageManager, tmp_path: Path):
        """保留期外的按天文件在写入时被清掉。"""
        run_dir = tmp_path / "schedule_runs"
        run_dir.mkdir(parents=True, exist_ok=True)
        expired = run_dir / "2020-01-01.jsonl"
        expired.write_text("", encoding="utf-8")

        await storage.record_schedule_run(self._record("t1", datetime.now().isoformat()))

        assert not expired.exists()
        assert (run_dir / f"{datetime.now().date().isoformat()}.jsonl").exists()


class TestScheduleRunFromQueue:
    """task_queue 终态事件落执行记录（只对调度来源）。"""

    @staticmethod
    def _entry(**kwargs) -> QueueEntry:
        task = Task(
            workspace_id="general",
            task_id="t1",
            metadata={
                "source": "qq",
                "source_type": "scheduler",
                "channel_metadata": {
                    "schedule_id": "sch-1",
                    "schedule_name": "拿咖啡提醒",
                    "task_type": "once",
                    "pinned_channel": True,
                },
            },
        )
        params = {
            "task_id": "t1",
            "user_id": "default",
            "session_id": "general_main",
            "description": "【系统触发·定时任务】提醒用户：该去拿咖啡啦",
            "priority": 0,
            "enqueued_at": "2026-05-01T10:00:00",
            "task": task,
        }
        params.update(kwargs)
        return QueueEntry(**params)

    def test_elapsed_ms(self):
        assert _elapsed_ms("2026-05-01T10:00:00", "2026-05-01T10:00:01.500000") == 1500
        assert _elapsed_ms("", "2026-05-01T10:00:00") is None
        assert _elapsed_ms("bad", "2026-05-01T10:00:00") is None

    @pytest.mark.asyncio
    async def test_terminal_event_writes_record(self):
        storage = MagicMock()
        storage.append_queue_event = AsyncMock()
        storage.record_schedule_run = AsyncMock()
        queue = TaskQueue(storage_manager=storage, event_bus=MagicMock())

        await queue._append_event("completed", self._entry())

        storage.record_schedule_run.assert_awaited_once()
        record = storage.record_schedule_run.await_args.args[0]
        assert record["schedule_id"] == "sch-1"
        assert record["schedule_name"] == "拿咖啡提醒"
        assert record["task_type"] == "once"
        assert record["task_id"] == "t1"
        assert record["status"] == "completed"
        assert record["channel"] == "qq"
        assert record["triggered_at"] == "2026-05-01T10:00:00"
        assert isinstance(record["duration_ms"], int)

    @pytest.mark.asyncio
    async def test_cancelled_event_writes_record(self):
        storage = MagicMock()
        storage.append_queue_event = AsyncMock()
        storage.record_schedule_run = AsyncMock()
        queue = TaskQueue(storage_manager=storage, event_bus=MagicMock())

        await queue._append_event("cancelled", self._entry())

        record = storage.record_schedule_run.await_args.args[0]
        assert record["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_process_events_do_not_write_record(self):
        """enqueued/dequeued/updated 是过程事件，不该出现在执行记录里。"""
        storage = MagicMock()
        storage.append_queue_event = AsyncMock()
        storage.record_schedule_run = AsyncMock()
        queue = TaskQueue(storage_manager=storage, event_bus=MagicMock())

        for event in ("enqueued", "dequeued", "updated"):
            await queue._append_event(event, self._entry())

        storage.record_schedule_run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_non_scheduler_source_does_not_write_record(self):
        storage = MagicMock()
        storage.append_queue_event = AsyncMock()
        storage.record_schedule_run = AsyncMock()
        queue = TaskQueue(storage_manager=storage, event_bus=MagicMock())
        entry = self._entry()
        entry.task.metadata = {"source": "web"}

        await queue._append_event("completed", entry)

        storage.record_schedule_run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_record_failure_is_swallowed(self):
        """执行记录是观测数据，写失败只告警，不能带崩调度主流程。"""
        storage = MagicMock()
        storage.append_queue_event = AsyncMock()
        storage.record_schedule_run = AsyncMock(side_effect=OSError("disk full"))
        queue = TaskQueue(storage_manager=storage, event_bus=MagicMock())

        await queue._append_event("completed", self._entry())

        storage.record_schedule_run.assert_awaited_once()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
