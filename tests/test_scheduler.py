"""Tests for SchedulerAgent."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.io.scheduler_agent import SchedulerAgent
from crescent.models.message import ChannelMessage
from crescent.models.schedule import ScheduledTask


def _make_storage():
    s = MagicMock()
    s.get_scheduled_tasks = AsyncMock(return_value=[])
    s.save_scheduled_task = AsyncMock()
    s.delete_scheduled_task = AsyncMock()
    s.get_presence = AsyncMock(return_value=None)
    return s


def _make_sm():
    sm = MagicMock()
    sm.process_input = AsyncMock()
    return sm


def _sch(storage=None, sm=None):
    return SchedulerAgent(
        session_manager=sm or _make_sm(),
        storage_manager=storage or _make_storage(),
    )


class TestScheduledTaskModel:
    def test_defaults(self):
        t = ScheduledTask()
        assert t.schedule_id == ""
        assert t.enabled is True
        assert t.trigger_count == 0
        assert t.last_error is None

    def test_full(self):
        t = ScheduledTask(schedule_id="s1", name="a", cron_expression="0 8 * * *", trigger_count=3)
        assert t.trigger_count == 3


class TestSchedulerLifecycle:
    async def test_start_loads_tasks(self):
        st = _make_storage()
        st.get_scheduled_tasks = AsyncMock(return_value=[
            ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *"),
        ])
        sch = _sch(storage=st)
        await sch.start()
        try:
            assert sch.task_count == 1
            assert sch.is_running
        finally:
            await sch.stop()

    async def test_stop(self):
        sch = _sch()
        await sch.start()
        await sch.stop()
        assert not sch.is_running


class TestSchedulerCRUD:
    async def test_add_auto_id(self):
        sch = _sch()
        t = await sch.add_task(ScheduledTask(name="t", cron_expression="0 8 * * *"))
        assert t.schedule_id != ""
        assert sch.task_count == 1

    async def test_add_with_id(self):
        sch = _sch()
        t = await sch.add_task(ScheduledTask(schedule_id="c1", name="t", cron_expression="0 8 * * *"))
        assert t.schedule_id == "c1"

    async def test_add_computes_next_run(self):
        sch = _sch()
        t = await sch.add_task(ScheduledTask(name="t", cron_expression="0 8 * * *"))
        assert t.next_run is not None

    async def test_remove(self):
        sch = _sch()
        await sch.add_task(ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *"))
        assert await sch.remove_task("s1") is True
        assert sch.task_count == 0

    async def test_remove_nonexistent(self):
        sch = _sch()
        assert await sch.remove_task("x") is False

    async def test_update(self):
        sch = _sch()
        await sch.add_task(ScheduledTask(schedule_id="s1", name="old", cron_expression="0 8 * * *"))
        t = await sch.update_task("s1", {"name": "new"})
        assert t.name == "new"

    async def test_update_nonexistent(self):
        sch = _sch()
        assert await sch.update_task("x", {"name": "y"}) is None

    async def test_get_task(self):
        sch = _sch()
        await sch.add_task(ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *"))
        assert sch.get_task("s1").name == "t"
        assert sch.get_task("x") is None

    async def test_list_tasks(self):
        sch = _sch()
        await sch.add_task(ScheduledTask(schedule_id="s1", name="a", cron_expression="0 8 * * *"))
        await sch.add_task(ScheduledTask(schedule_id="s2", name="b", cron_expression="0 9 * * *"))
        assert len(sch.list_tasks()) == 2

    async def test_toggle(self):
        sch = _sch()
        await sch.add_task(ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *", enabled=True))
        t = await sch.toggle_task("s1")
        assert t.enabled is False
        t = await sch.toggle_task("s1")
        assert t.enabled is True

    async def test_toggle_nonexistent(self):
        sch = _sch()
        assert await sch.toggle_task("x") is None

    async def test_id_not_overwritten(self):
        sch = _sch()
        await sch.add_task(ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *"))
        t = await sch.update_task("s1", {"schedule_id": "hacked"})
        assert t.schedule_id == "s1"


class TestSchedulerTrigger:
    async def test_trigger_now(self):
        sm = _make_sm()
        sch = _sch(sm=sm)
        await sch.add_task(ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *", skill_name="sk"))
        assert await sch.trigger_now("s1") is True
        await asyncio.sleep(0.05)
        sm.process_input.assert_called_once()
        msg = sm.process_input.call_args[0][0]
        # 经 Presence 解析后无活跃端 → 回落到默认 target_channel（web）
        assert msg.channel_type == "web"
        assert msg.message_type == "scheduled_trigger"

    async def test_trigger_nonexistent(self):
        sch = _sch()
        assert await sch.trigger_now("x") is False

    async def test_trigger_increments_count(self):
        sch = _sch(sm=_make_sm())
        await sch.add_task(ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *", skill_name="sk"))
        await sch.trigger_now("s1")
        await asyncio.sleep(0.05)
        assert sch.get_task("s1").trigger_count == 1
        assert sch.get_task("s1").last_run is not None

    async def test_trigger_error_recorded(self):
        sm = _make_sm()
        sm.process_input = AsyncMock(side_effect=RuntimeError("boom"))
        sch = _sch(sm=sm)
        await sch.add_task(ScheduledTask(schedule_id="s1", name="t", cron_expression="0 8 * * *", skill_name="sk"))
        await sch.trigger_now("s1")
        await asyncio.sleep(0.05)
        assert "boom" in sch.get_task("s1").last_error


class TestShouldTrigger:
    def test_empty_cron(self):
        assert _sch()._should_trigger(ScheduledTask(cron_expression="")) is False

    def test_invalid_cron(self):
        assert _sch()._should_trigger(ScheduledTask(cron_expression="bad")) is False

    def test_every_minute(self):
        assert _sch()._should_trigger(ScheduledTask(cron_expression="* * * * *")) is True

    def test_no_repeat_same_minute(self):
        t = ScheduledTask(cron_expression="* * * * *", last_run=datetime.now(timezone.utc).isoformat())
        assert _sch()._should_trigger(t) is False


class TestComputeNextRun:
    def test_valid(self):
        r = SchedulerAgent._compute_next_run("0 8 * * *")
        assert r is not None
        assert datetime.fromisoformat(r).hour == 8

    def test_empty(self):
        assert SchedulerAgent._compute_next_run("") is None

    def test_invalid(self):
        assert SchedulerAgent._compute_next_run("bad") is None


class TestStorageManagerSchedule:
    async def test_get_all_empty_user(self, tmp_path):
        from crescent.storage.file_stores import FileAppendStore, FileStateStore
        from crescent.storage.storage_manager import StorageManager
        st = FileStateStore(str(tmp_path))
        ap = FileAppendStore(str(tmp_path))
        sm = StorageManager(st, ap, base_dir=str(tmp_path))
        await sm.save_scheduled_task(ScheduledTask(schedule_id="s1", user_id="u1", name="a", cron_expression="0 8 * * *"))
        await sm.save_scheduled_task(ScheduledTask(schedule_id="s2", user_id="u2", name="b", cron_expression="0 9 * * *"))
        assert len(await sm.get_scheduled_tasks("")) == 2
        assert len(await sm.get_scheduled_tasks("u1")) == 1

    async def test_delete(self, tmp_path):
        from crescent.storage.file_stores import FileAppendStore, FileStateStore
        from crescent.storage.storage_manager import StorageManager
        st = FileStateStore(str(tmp_path))
        ap = FileAppendStore(str(tmp_path))
        sm = StorageManager(st, ap, base_dir=str(tmp_path))
        await sm.save_scheduled_task(ScheduledTask(schedule_id="s1", user_id="u1", name="a", cron_expression="0 8 * * *"))
        assert len(await sm.get_scheduled_tasks("")) == 1
        await sm.delete_scheduled_task("s1")
        assert len(await sm.get_scheduled_tasks("")) == 0
