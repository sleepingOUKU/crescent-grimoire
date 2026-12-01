"""TaskQueue delegation 组级调度域测试。

对应设计与裁定: docs/设计文档/执行层.md
§5.1 + §10.2（组级调度域）、§10.8（测试护栏）。

覆盖:
- 同组子任务真并发（不再被父任务的会话门闩压成串行）
- 组内并发上限生效，且 0 值回落到全局 max_concurrent
- 普通条目（无组）仍严格串行——门闩语义回归
- 组计数在完成 / 取消 / 重复收尾三条路径上恰好释放一次
- _select_next 跳过已满组，避免队首阻塞
- 组字段随 queue journal 持久化并可被恢复

注意（踩过的坑）: 阻塞 executor 必须用**闭包强引用**的 ``asyncio.Event``，
不要写 ``await asyncio.Event().wait()``——匿名临时对象在事件循环被复用
（如同文件内多测试共跑）时会失效，挂起被提前唤醒，导致 executor 提前返回、
组计数被意外释放，表现为与本测试无关的断言失败。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from crescent.execution.task_queue import QueueEntry, TaskQueue


def _make_queue(
    max_concurrent: int = 3,
    max_waiting_per_session: int = 3,
    storage=None,
):
    return TaskQueue(
        storage_manager=storage or AsyncMock(),
        event_bus=AsyncMock(),
        max_concurrent=max_concurrent,
        max_waiting_per_session=max_waiting_per_session,
    )


def _group_entry(
    task_id: str,
    group: str,
    limit: int,
    session_id: str = "general_main",
    description: str = "",
) -> QueueEntry:
    return QueueEntry(
        task_id=task_id,
        user_id="u",
        session_id=session_id,
        description=description or task_id,
        concurrency_group=group,
        max_concurrent_in_group=limit,
    )


def _plain_entry(task_id: str, session_id: str = "s1") -> QueueEntry:
    return QueueEntry(
        task_id=task_id,
        user_id="u",
        session_id=session_id,
        description=task_id,
    )


class TestGroupConcurrency:
    """组内并发与上限。"""

    @pytest.mark.asyncio
    async def test_same_group_all_start_when_within_limit(self):
        """同批次三子任务在 max_parallel=3、全局槽位 3 时全部立即开始。

        这是本次修复的核心验收项：修复前三者因共享父任务 session_id 被会话门闩
        串行，即使全局有空槽也只能排队。
        """
        queue = _make_queue(max_concurrent=3)
        started: list[str] = []
        release = asyncio.Event()

        async def blocking_executor(entry):
            started.append(entry.task_id)
            await release.wait()

        queue.set_executor(blocking_executor)

        results = []
        for name in ("agentloop", "context", "channels"):
            results.append(await queue.submit(_group_entry(name, "delegation:d1", 3)))

        assert [r["status"] for r in results] == ["running", "running", "running"]
        await asyncio.sleep(0.05)  # 让 create_task 的 executor 真正启动

        assert queue._group_running["delegation:d1"] == 3
        assert queue._available_slots == 0
        # 共享同一 session_id，但均未占用会话门闩
        assert queue.session_busy("general_main") is False
        assert set(started) == {"agentloop", "context", "channels"}

        release.set()

    @pytest.mark.asyncio
    async def test_group_limit_enforced(self):
        """max_parallel=2 时任意时刻至多两个该批次子任务运行，第三个排队。"""
        queue = _make_queue(max_concurrent=5)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        r1 = await queue.submit(_group_entry("a", "delegation:d1", 2))
        r2 = await queue.submit(_group_entry("b", "delegation:d1", 2))
        r3 = await queue.submit(_group_entry("c", "delegation:d1", 2))

        assert r1["status"] == "running"
        assert r2["status"] == "running"
        assert r3["status"] == "queued"
        assert queue._group_running["delegation:d1"] == 2
        # 全局仍有空槽（5-2=3），说明排队确由组上限而非槽位造成
        assert queue._available_slots == 3

        release.set()

    @pytest.mark.asyncio
    async def test_group_limit_zero_falls_back_to_global(self):
        """max_concurrent_in_group=0 回落到全局 max_concurrent，不留无上限态。"""
        queue = _make_queue(max_concurrent=2)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        r1 = await queue.submit(_group_entry("a", "delegation:d1", 0))
        r2 = await queue.submit(_group_entry("b", "delegation:d1", 0))
        r3 = await queue.submit(_group_entry("c", "delegation:d1", 0))

        assert r1["status"] == "running"
        assert r2["status"] == "running"
        assert r3["status"] == "queued"

        release.set()

    @pytest.mark.asyncio
    async def test_different_groups_do_not_block_each_other(self):
        """不同 delegation 批次各有独立计数，互不挤占上限。"""
        queue = _make_queue(max_concurrent=4)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        r1 = await queue.submit(_group_entry("a1", "delegation:d1", 1))
        r2 = await queue.submit(_group_entry("b1", "delegation:d2", 1))

        assert r1["status"] == "running"
        assert r2["status"] == "running"
        assert queue._group_running == {"delegation:d1": 1, "delegation:d2": 1}

        release.set()


class TestSessionGateRegression:
    """普通条目仍保持会话级串行。"""

    @pytest.mark.asyncio
    async def test_plain_entries_still_serialized_per_session(self):
        """无 concurrency_group 的条目：同会话第二个仍必须排队。"""
        queue = _make_queue(max_concurrent=3)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        r1 = await queue.submit(_plain_entry("t1", "s1"))
        assert r1["status"] == "running"
        assert queue.session_busy("s1") is True

        r2 = await queue.submit(_plain_entry("t2", "s1"))
        assert r2["status"] == "queued"
        assert queue._group_running == {}

        release.set()

    @pytest.mark.asyncio
    async def test_group_entry_does_not_occupy_session_gate(self):
        """组条目跳过门闩，且不写入 _session_running（避免误释放父任务门闩）。"""
        queue = _make_queue(max_concurrent=3)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        await queue.submit(_group_entry("sub", "delegation:d1", 2))
        assert "general_main" not in queue._session_running

        release.set()


class TestGroupRelease:
    """组计数恰好释放一次。"""

    @pytest.mark.asyncio
    async def test_released_on_completion(self):
        queue = _make_queue(max_concurrent=3)

        async def quick_executor(entry):
            return None

        queue.set_executor(quick_executor)

        await queue.submit(_group_entry("a", "delegation:d1", 3))
        assert queue._group_running["delegation:d1"] == 1

        await asyncio.sleep(0.05)
        assert "delegation:d1" not in queue._group_running
        assert queue._available_slots == 3

    @pytest.mark.asyncio
    async def test_released_on_cancel(self):
        """取消运行中任务时组计数同样释放（否则后续同组条目永久排队）。"""
        queue = _make_queue(max_concurrent=1)

        async def cancel_waiting_executor(entry):
            cancel_evt = queue.get_cancel_event(entry.task_id)
            if cancel_evt:
                await cancel_evt.wait()

        queue.set_executor(cancel_waiting_executor)

        await queue.submit(_group_entry("a", "delegation:d1", 1, session_id="s1"))
        await asyncio.sleep(0.05)
        assert queue._group_running["delegation:d1"] == 1

        assert await queue.cancel_task("a")
        await asyncio.sleep(0.1)

        assert "delegation:d1" not in queue._group_running
        assert queue._available_slots == 1

    @pytest.mark.asyncio
    async def test_double_completion_does_not_double_release(self):
        """重复收尾回调不得重复释放组计数（计数不会变负或误删他组）。"""
        queue = _make_queue(max_concurrent=3)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        await queue.submit(_group_entry("a", "delegation:d1", 3))
        await queue.submit(_group_entry("b", "delegation:d1", 3))
        await asyncio.sleep(0.05)
        assert sorted(queue._running) == ["a", "b"]
        assert queue._group_running["delegation:d1"] == 2

        # 手动释放 a（模拟 on_task_completed）
        await queue.on_task_completed("a", "completed")
        assert queue._group_running["delegation:d1"] == 1
        assert list(queue._running) == ["b"]

        # 再次回调：两条字典均无 a，应直接返回，不重复扣减 b 的额度
        await queue.on_task_completed("a", "completed")
        assert queue._group_running["delegation:d1"] == 1
        assert list(queue._running) == ["b"]

        release.set()


class TestSelectNext:
    """_select_next 跳过已满组，防止队首阻塞。"""

    def test_skips_full_group_and_picks_other(self):
        """队首组已满时，应取后面的其他组条目，而不是返回 None。"""
        queue = _make_queue(max_concurrent=5)
        full = _group_entry("full1", "delegation:d1", 1)
        other = _group_entry("other1", "delegation:d2", 1)
        queue._waiting = [full, other]
        queue._group_running = {"delegation:d1": 1}

        picked = queue._select_next()
        assert picked is not None
        assert picked.task_id == "other1"

    def test_returns_none_when_all_blocked(self):
        """全部组成员已满时返回 None（下一次完成事件再调度）。"""
        queue = _make_queue(max_concurrent=5)
        queue._waiting = [_group_entry("full1", "delegation:d1", 1)]
        queue._group_running = {"delegation:d1": 1}

        assert queue._select_next() is None

    @pytest.mark.asyncio
    async def test_dequeue_fills_all_available_slots(self):
        """循环填槽：一次完成事件应填满所有可用槽位（§10.2 调整三）。"""
        queue = _make_queue(max_concurrent=3, max_waiting_per_session=10)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        # 直接构造等待队列，绕过 submit 的立即执行判定
        queue._waiting = [
            _group_entry("a", "delegation:d1", 3),
            _group_entry("b", "delegation:d1", 3),
            _group_entry("c", "delegation:d1", 3),
        ]

        await queue._dequeue_next()

        assert queue._waiting == []
        assert queue._group_running["delegation:d1"] == 3
        assert queue._available_slots == 0

        release.set()


class TestJournal:
    """组字段随 journal 持久化并可恢复。"""

    @pytest.mark.asyncio
    async def test_append_event_includes_group_fields(self):
        storage = AsyncMock()
        events: list[dict] = []
        storage.append_queue_event = AsyncMock(side_effect=lambda ev: events.append(ev))
        queue = _make_queue(storage=storage)
        release = asyncio.Event()

        async def blocking_executor(entry):
            await release.wait()

        queue.set_executor(blocking_executor)

        await queue.submit(_group_entry("a", "delegation:d1", 2))

        assert events, "应写入 queue journal"
        for ev in events:
            assert ev.get("concurrency_group") == "delegation:d1"
            assert ev.get("max_concurrent_in_group") == 2

        release.set()

    @pytest.mark.asyncio
    async def test_recover_restores_group_fields(self):
        """重启恢复后组字段必须还原，否则同批次会被会话门闩重新串行化。"""
        storage = AsyncMock()
        storage.get_queue_events = AsyncMock(
            return_value=[
                {
                    "event": "enqueued",
                    "task_id": "sub_a",
                    "user_id": "u",
                    "session_id": "general_main",
                    "description": "a",
                    "priority": 1,
                    "ts": "2026-09-23T14:00:00",
                    "concurrency_group": "delegation:d1",
                    "max_concurrent_in_group": 3,
                },
                {
                    "event": "enqueued",
                    "task_id": "sub_b",
                    "user_id": "u",
                    "session_id": "general_main",
                    "description": "b",
                    "priority": 1,
                    "ts": "2026-09-23T14:00:01",
                    "concurrency_group": "delegation:d1",
                    "max_concurrent_in_group": 3,
                },
            ]
        )
        queue = _make_queue(storage=storage)

        await queue._recover_from_journal()

        assert len(queue._waiting) == 2
        for entry in queue._waiting:
            assert entry.concurrency_group == "delegation:d1"
            assert entry.max_concurrent_in_group == 3
        # 恢复后无运行中任务，组计数为空，等待重新调度时重建
        assert queue._group_running == {}

    @pytest.mark.asyncio
    async def test_recover_without_group_fields_stays_plain(self):
        """旧 journal（无组字段）恢复为普通条目，走会话门闩，保持向后兼容。"""
        storage = AsyncMock()
        storage.get_queue_events = AsyncMock(
            return_value=[
                {
                    "event": "enqueued",
                    "task_id": "legacy",
                    "user_id": "u",
                    "session_id": "s1",
                    "description": "legacy",
                    "priority": 1,
                    "ts": "2026-09-23T14:00:00",
                }
            ]
        )
        queue = _make_queue(storage=storage)

        await queue._recover_from_journal()

        assert len(queue._waiting) == 1
        assert queue._waiting[0].concurrency_group == ""
        assert queue._waiting[0].max_concurrent_in_group == 0
