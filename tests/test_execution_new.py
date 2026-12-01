"""
execution 层测试 — TaskQueue, TaskRegistry, InterventionQueue.

测试范围: 执行层核心功能 (TaskAgent 需要 Mock LLM，单独测试)
依赖: asyncio, tempfile, unittest.mock
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.core.event_bus import EventType
from crescent.execution.intervention_queue import InterventionQueue
from crescent.execution.task_queue import QueueEntry, TaskQueue
from crescent.execution.task_registry import RunningTaskInfo, TaskRegistry
from crescent.models.intent import RunningTaskSummary
from crescent.models.task import AgentLoop, Task, TaskStatus


# ── Fixtures ──


@pytest.fixture
def data_dir(tmp_path):
    """创建临时数据目录。"""
    return tmp_path


@pytest.fixture
def task_registry():
    """创建 TaskRegistry 实例。"""
    return TaskRegistry()


@pytest.fixture
def intervention_queue():
    """创建 InterventionQueue 实例。"""
    return InterventionQueue()


@pytest.fixture
def task_queue(data_dir):
    """创建 TaskQueue 实例。"""
    return TaskQueue(
        storage_manager=AsyncMock(),
        event_bus=AsyncMock(),
        max_concurrent=3,
    )


@pytest.fixture
def sample_task():
    """创建示例 Task。"""
    return Task(
        task_id="task_001",
        workspace_id="ws1",
        user_id="user1",
        session_id="session1",
        description="测试任务",
        agent_type="task",
    )


# ── TaskRegistry 测试 ──


class TestTaskRegistry:
    """TaskRegistry 测试用例。"""

    def test_register_and_get(self, task_registry):
        """测试注册和获取任务。"""
        info = RunningTaskInfo(
            task_id="task_001",
            description="测试任务",
            user_id="user1",
            current_loop=0,
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )

        task_registry.register(info.task_id, info)
        retrieved = task_registry.get_task(info.task_id)

        assert retrieved is not None
        assert retrieved.task_id == "task_001"
        assert retrieved.description == "测试任务"

    def test_get_running_tasks(self, task_registry):
        """测试获取运行中的任务列表。"""
        info1 = RunningTaskInfo(
            task_id="task_001",
            description="任务1",
            user_id="user1",
            current_loop=1,
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )
        info2 = RunningTaskInfo(
            task_id="task_002",
            description="任务2",
            user_id="user1",
            current_loop=2,
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )

        task_registry.register(info1.task_id, info1)
        task_registry.register(info2.task_id, info2)

        running = task_registry.get_running_tasks("user1")
        assert len(running) == 2

    def test_get_running_tasks_different_users(self, task_registry):
        """测试不同用户的任务隔离。"""
        info1 = RunningTaskInfo(
            task_id="task_001",
            description="用户1的任务",
            user_id="user1",
            current_loop=0,
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )
        info2 = RunningTaskInfo(
            task_id="task_002",
            description="用户2的任务",
            user_id="user2",
            current_loop=0,
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )

        task_registry.register(info1.task_id, info1)
        task_registry.register(info2.task_id, info2)

        user1_tasks = task_registry.get_running_tasks("user1")
        user2_tasks = task_registry.get_running_tasks("user2")

        assert len(user1_tasks) == 1
        assert len(user2_tasks) == 1
        assert user1_tasks[0].task_id == "task_001"
        assert user2_tasks[0].task_id == "task_002"

    def test_update(self, task_registry):
        """测试更新任务信息。"""
        info = RunningTaskInfo(
            task_id="task_001",
            description="测试任务",
            user_id="user1",
            current_loop=0,
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )

        task_registry.register(info.task_id, info)
        task_registry.update(info.task_id, 3, [{"tool": "file_read"}])

        retrieved = task_registry.get_task(info.task_id)
        assert retrieved.current_loop == 3
        assert len(retrieved.recent_actions) == 1

    def test_unregister(self, task_registry):
        """测试注销任务。"""
        info = RunningTaskInfo(
            task_id="task_001",
            description="测试任务",
            user_id="user1",
            current_loop=0,
            started_at=datetime.now(timezone.utc).isoformat(),
            intervention_queue=InterventionQueue(),
        )

        task_registry.register(info.task_id, info)
        task_registry.unregister(info.task_id)

        assert task_registry.get_task(info.task_id) is None

    def test_unregister_not_exists(self, task_registry):
        """测试注销不存在的任务 (不应抛出异常)。"""
        task_registry.unregister("nonexistent")  # Should not raise


# ── InterventionQueue 测试 ──


class TestInterventionQueue:
    """InterventionQueue 测试用例。"""

    def test_push_and_pop(self, intervention_queue):
        """测试推送和弹出干预指令。"""
        intervention_queue.push("停止执行")
        intervention_queue.push("换个方法")

        popped = intervention_queue.pop_all()

        assert len(popped) == 2
        assert popped[0].content == "停止执行"
        assert popped[1].content == "换个方法"

    def test_pop_all_clears_queue(self, intervention_queue):
        """测试弹出所有干预后队列清空。"""
        intervention_queue.push("干预1")
        intervention_queue.push("干预2")

        _ = intervention_queue.pop_all()
        second_pop = intervention_queue.pop_all()

        assert len(second_pop) == 0

    def test_pop_empty_queue(self, intervention_queue):
        """测试弹出空队列。"""
        popped = intervention_queue.pop_all()
        assert len(popped) == 0

    def test_multiple_push_pop_cycles(self, intervention_queue):
        """测试多次推送/弹出循环。"""
        intervention_queue.push("第一轮")
        first = intervention_queue.pop_all()
        assert len(first) == 1

        intervention_queue.push("第二轮")
        second = intervention_queue.pop_all()
        assert len(second) == 1


# ── TaskQueue 测试 ──


class TestTaskQueue:
    """TaskQueue 测试用例。"""

    @pytest.mark.asyncio
    async def test_submit_task_direct_execution(self, task_queue, sample_task):
        """测试提交任务 (直接执行，未达 max_concurrent)。"""
        executed_tasks = []

        async def executor(entry):
            executed_tasks.append(entry.task.task_id)
            await asyncio.sleep(0.01)  # Simulate work
            return {"status": "completed", "task_id": entry.task.task_id}

        task_queue.set_executor(executor)

        entry = QueueEntry(
            task_id=sample_task.task_id,
            user_id=sample_task.user_id,
            session_id=sample_task.session_id,
            description=sample_task.description,
            task=sample_task,
        )

        result = await task_queue.submit(entry)

        assert result["status"] in ("running", "completed")
        # executor 在后台任务中运行，等待其启动并完成
        await asyncio.sleep(0.05)
        assert len(executed_tasks) == 1
        assert executed_tasks[0] == "task_001"

    @pytest.mark.asyncio
    async def test_submit_task_queueing(self, task_queue):
        """测试任务排队 (超过 max_concurrent)。"""
        execution_count = 0
        max_concurrent = 3

        async def slow_executor(entry):
            nonlocal execution_count
            execution_count += 1
            await asyncio.sleep(0.1)  # Slow execution
            return {"status": "completed", "task_id": entry.task.task_id}

        task_queue.set_executor(slow_executor)

        # Submit more tasks than max_concurrent
        # 注：会话级串行下同一 session 只能有 1 个任务运行，故用不同 session 验证全局并发
        tasks = []
        for i in range(5):
            task = Task(
                task_id=f"task_{i:03d}",
                workspace_id="ws1",
                user_id="user1",
                session_id=f"session_{i:03d}",
                description=f"任务 {i}",
                agent_type="task",
            )
            tasks.append(task)
            entry = QueueEntry(
                task_id=task.task_id,
                user_id=task.user_id,
                session_id=task.session_id,
                description=task.description,
                task=task,
            )
            result = await task_queue.submit(entry)
            # First 3 should be executing, rest should be queued
            if i < max_concurrent:
                assert result["status"] in ("running", "completed")
            else:
                assert result["status"] == "queued"

        # Wait for all to complete
        await asyncio.sleep(0.5)
        assert execution_count == 5

    @pytest.mark.asyncio
    async def test_queue_persistence(self, task_queue, data_dir, sample_task):
        """测试队列持久化 (append store)。"""
        # Mock storage manager to use real temp directory
        from crescent.storage.file_stores import FileAppendStore, FileStateStore
        from crescent.storage.storage_manager import StorageManager

        state_store = FileStateStore(str(data_dir))
        append_store = FileAppendStore(str(data_dir))
        real_storage = StorageManager(state_store, append_store, base_dir=str(data_dir))

        task_queue._storage = real_storage

        entry = QueueEntry(
            task_id=sample_task.task_id,
            user_id=sample_task.user_id,
            session_id=sample_task.session_id,
            description=sample_task.description,
            task=sample_task,
        )

        await task_queue.submit(entry)

        # Check if queue.jsonl was created
        queue_file = data_dir / "queue.jsonl"
        # Note: queue persistence might not be implemented yet
        # This test is for future verification

    @pytest.mark.asyncio
    async def test_task_completed_callback(self, task_queue, sample_task):
        """测试任务完成回调 (释放并发槽位与会话门闩)。"""

        async def executor(entry):
            return {"status": "completed", "task_id": entry.task.task_id}

        task_queue.set_executor(executor)

        entry = QueueEntry(
            task_id=sample_task.task_id,
            user_id=sample_task.user_id,
            session_id=sample_task.session_id,
            description=sample_task.description,
            task=sample_task,
        )

        assert task_queue._available_slots == 3
        await task_queue.submit(entry)
        await asyncio.sleep(0.05)

        # executor 结束后 on_task_completed 自动释放槽位与门闩
        assert task_queue._available_slots == 3
        assert not task_queue.session_busy(sample_task.session_id)
        assert sample_task.task_id not in task_queue._running

    def test_get_queue_status(self, task_queue):
        """测试获取队列状态。"""
        status = task_queue.get_queue_status()

        assert "max_concurrent" in status
        assert "running" in status
        assert "waiting" in status
        assert status["max_concurrent"] == 3

    # -- 会话级多任务队列（设计文档 §3）--

    @pytest.mark.asyncio
    async def test_session_serialization(self, task_queue):
        """同会话串行：第二个任务排队，第一个完成后自动唤醒。"""
        executed = []
        release = asyncio.Event()

        async def blocking_executor(entry):
            executed.append(entry.task_id)
            await release.wait()
            return {"status": "completed", "task_id": entry.task_id}

        task_queue.set_executor(blocking_executor)

        entry1 = QueueEntry(
            task_id="t1", user_id="u", session_id="s1", description="任务1"
        )
        entry2 = QueueEntry(
            task_id="t2", user_id="u", session_id="s1", description="任务2"
        )

        r1 = await task_queue.submit(entry1)
        assert r1["status"] == "running"
        assert task_queue.session_busy("s1")

        # 同会话第二个任务必须排队（即使全局有空位）
        r2 = await task_queue.submit(entry2)
        assert r2["status"] == "queued"
        assert len(task_queue.get_waiting_for_session("s1")) == 1

        # 完成后自动唤醒下一个
        release.set()
        await asyncio.sleep(0.05)
        assert executed == ["t1", "t2"]
        release.set()  # 放行 t2
        await asyncio.sleep(0.05)
        assert not task_queue.session_busy("s1")

    @pytest.mark.asyncio
    async def test_session_queue_full_rejected(self):
        """会话队列深度限制：队满拒绝，priority=0 豁免。"""
        queue = TaskQueue(
            storage_manager=AsyncMock(),
            event_bus=AsyncMock(),
            max_concurrent=3,
            max_waiting_per_session=2,
        )

        async def blocking_executor(entry):
            await asyncio.sleep(10)

        queue.set_executor(blocking_executor)

        await queue.submit(
            QueueEntry(task_id="t0", user_id="u", session_id="s1", description="运行中")
        )
        for i in range(2):
            r = await queue.submit(
                QueueEntry(
                    task_id=f"w{i}", user_id="u", session_id="s1", description=f"排队{i}"
                )
            )
            assert r["status"] == "queued"

        # 第三个排队任务被拒
        r = await queue.submit(
            QueueEntry(task_id="w2", user_id="u", session_id="s1", description="超额")
        )
        assert r["status"] == "rejected"
        assert r["reason"] == "session_queue_full"

        # priority=0（定时任务）豁免队深限制
        r = await queue.submit(
            QueueEntry(
                task_id="sched", user_id="u", session_id="s1",
                description="定时", priority=0,
            )
        )
        assert r["status"] == "queued"
        # 且排在队首（下一个被唤醒的任务）
        waiting = queue.get_waiting_for_session("s1")
        assert waiting[0].task_id == "sched"

    @pytest.mark.asyncio
    async def test_update_waiting_task(self, task_queue):
        """修改排队任务描述（仅排队态允许）。"""

        async def blocking_executor(entry):
            await asyncio.sleep(10)

        task_queue.set_executor(blocking_executor)

        await task_queue.submit(
            QueueEntry(task_id="t0", user_id="u", session_id="s1", description="运行中")
        )
        await task_queue.submit(
            QueueEntry(task_id="w0", user_id="u", session_id="s1", description="旧描述")
        )

        assert await task_queue.update_waiting_task("w0", "新描述")
        waiting = task_queue.get_waiting_for_session("s1")
        assert waiting[0].description == "新描述"
        # 运行中任务不在排队队列，修改失败
        assert not await task_queue.update_waiting_task("t0", "×")

    @pytest.mark.asyncio
    async def test_dequeue_next_requeue_on_failure(self):
        """回归：_dequeue_next 出队竞态失败时任务重新入队，不丢失（P0 修复）。"""
        queue = TaskQueue(
            storage_manager=AsyncMock(),
            event_bus=AsyncMock(),
            max_concurrent=1,
            max_waiting_per_session=3,
        )

        async def blocking_executor(entry):
            await asyncio.sleep(100)

        queue.set_executor(blocking_executor)

        await queue.submit(
            QueueEntry(task_id="t1", user_id="u", session_id="s1", description="任务1")
        )
        await queue.submit(
            QueueEntry(task_id="t2", user_id="u", session_id="s1", description="任务2")
        )
        assert [e.task_id for e in queue._waiting] == ["t2"]

        # 模拟 on_task_completed 前半段已释放 slot/门闩，但并发 submit 抢先占用 slot
        queue._session_running.pop("s1", None)
        queue._available_slots += 1
        queue._available_slots = 0  # 并发抢占后槽位耗尽

        await queue._dequeue_next()

        # 修复前：t2 被 remove 后未重新入队，静默丢失；修复后：重新入队等待下次调度
        assert [e.task_id for e in queue._waiting] == ["t2"]
        assert queue._available_slots == 0

    @pytest.mark.asyncio
    async def test_submit_position_session_local(self):
        """submit 返回的排队位次为会话内位次（与状态查询口径一致）。"""
        queue = TaskQueue(
            storage_manager=AsyncMock(),
            event_bus=AsyncMock(),
            max_concurrent=1,
            max_waiting_per_session=3,
        )

        async def blocking_executor(entry):
            await asyncio.sleep(100)

        queue.set_executor(blocking_executor)

        # 会话 s1 运行中 + 1 个排队；会话 s2 2 个排队（跨会话干扰）
        await queue.submit(
            QueueEntry(task_id="t0", user_id="u", session_id="s1", description="运行中")
        )
        r1 = await queue.submit(
            QueueEntry(task_id="w1", user_id="u", session_id="s1", description="s1排队1")
        )
        assert r1["status"] == "queued" and r1["position"] == 1
        for i in range(2):
            await queue.submit(
                QueueEntry(
                    task_id=f"x{i}", user_id="u", session_id="s2", description=f"s2排队{i}"
                )
            )
        r2 = await queue.submit(
            QueueEntry(task_id="w2", user_id="u", session_id="s1", description="s1排队2")
        )
        # 全局位次是 4，但会话内位次应为 2
        assert r2["status"] == "queued" and r2["position"] == 2

    @pytest.mark.asyncio
    async def test_update_waiting_task_persists_updated_event(self):
        """修改排队任务写入 updated 事件（重启恢复依赖）。"""
        storage = AsyncMock()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=AsyncMock(),
            max_concurrent=3,
            max_waiting_per_session=3,
        )

        async def blocking_executor(entry):
            await asyncio.sleep(10)

        queue.set_executor(blocking_executor)

        await queue.submit(
            QueueEntry(task_id="t0", user_id="u", session_id="s1", description="运行中")
        )
        await queue.submit(
            QueueEntry(task_id="w0", user_id="u", session_id="s1", description="旧描述")
        )
        storage.append_queue_event.reset_mock()

        assert await queue.update_waiting_task("w0", "新描述")

        # updated 事件携带修改后的描述与 ts 字段
        assert storage.append_queue_event.await_count == 1
        event = storage.append_queue_event.await_args.args[0]
        assert event["event"] == "updated"
        assert event["task_id"] == "w0"
        assert event["description"] == "新描述"
        assert event.get("ts"), "updated 事件必须携带 ts 字段供重启恢复排序"

    @pytest.mark.asyncio
    async def test_cancel_running_task_single_cancelled_event(self):
        """取消运行中任务只写一次 cancelled 事件（重复事件修复回归）。"""
        storage = AsyncMock()
        events: list[dict] = []
        storage.append_queue_event = AsyncMock(side_effect=lambda ev: events.append(ev))
        event_bus = AsyncMock()
        publishes: list[tuple] = []
        event_bus.publish = AsyncMock(side_effect=lambda t, d: publishes.append((t, d)))
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=event_bus,
            max_concurrent=1,
        )

        async def cancel_waiting_executor(entry):
            # 等待取消信号（模拟长任务被 cancel_task 终止）
            cancel_evt = queue.get_cancel_event(entry.task_id)
            if cancel_evt:
                await cancel_evt.wait()

        queue.set_executor(cancel_waiting_executor)

        await queue.submit(
            QueueEntry(task_id="t1", user_id="u", session_id="s1", description="运行中")
        )
        await asyncio.sleep(0.05)
        assert "t1" in queue._running
        events.clear()
        publishes.clear()

        assert await queue.cancel_task("t1")
        await asyncio.sleep(0.1)

        # 修复前：cancel_task 写一次 + executor 收尾的 on_task_completed 再写一次
        cancelled = [e for e in events if e["event"] == "cancelled"]
        assert len(cancelled) == 1
        cancelled_publish = [d for _, d in publishes if d.get("action") == "cancelled"]
        assert len(cancelled_publish) == 1
        # 槽位与会话门闩仍正确释放
        assert queue._available_slots == 1
        assert not queue.session_busy("s1")

    @pytest.mark.asyncio
    async def test_cancel_group_entry_releases_group_count(self):
        """取消组级调度域条目：全局槽位与组内计数都必须释放一次。

        与 delegation 组调度配套（docs/设计文档/执行层.md 调整二）：
        组条目跳过会话门闩但占用全局槽位与组计数，取消路径必须先释放组计数，
        否则同批次后续子任务会被"组已满"永久挡住。
        """
        storage = AsyncMock()
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=AsyncMock(),
            max_concurrent=2,
        )

        async def cancel_waiting_executor(entry):
            cancel_evt = queue.get_cancel_event(entry.task_id)
            if cancel_evt:
                await cancel_evt.wait()

        queue.set_executor(cancel_waiting_executor)

        await queue.submit(
            QueueEntry(
                task_id="sub_1",
                user_id="u",
                session_id="general_main",
                description="子任务1",
                concurrency_group="delegation:d1",
                max_concurrent_in_group=1,
            )
        )
        await asyncio.sleep(0.05)
        assert queue._group_running.get("delegation:d1") == 1
        assert queue._available_slots == 1

        assert await queue.cancel_task("sub_1")
        await asyncio.sleep(0.1)

        assert queue._group_running.get("delegation:d1", 0) == 0
        assert queue._available_slots == 2
        # 组条目不占会话门闩（由 §5.2 的 request 等待态提供门控）
        assert not queue.session_busy("general_main")

    @pytest.mark.asyncio
    async def test_append_event_has_ts_and_timestamp(self):
        """queue 事件同时写入 ts 与 timestamp（重启恢复排序依赖 ts）。"""
        storage = AsyncMock()
        events: list[dict] = []
        storage.append_queue_event = AsyncMock(side_effect=lambda ev: events.append(ev))
        queue = TaskQueue(
            storage_manager=storage,
            event_bus=AsyncMock(),
            max_concurrent=1,
        )

        async def quick_executor(entry):
            return None

        queue.set_executor(quick_executor)

        # 先占满唯一槽位，让 t1 走排队路径（产生 enqueued 事件）
        await queue.submit(
            QueueEntry(task_id="t0", user_id="u", session_id="s0", description="占位")
        )
        await queue.submit(
            QueueEntry(task_id="t1", user_id="u", session_id="s1", description="任务1")
        )
        # 完成回调会写 completed 事件
        await asyncio.sleep(0.1)

        # 完整事件链：enqueued → dequeued → completed，每条都带 ts + timestamp
        assert {e["event"] for e in events} == {"enqueued", "dequeued", "completed"}
        for ev in events:
            assert ev.get("ts"), f"{ev['event']} 事件缺少 ts 字段"
            assert ev.get("timestamp"), f"{ev['event']} 事件缺少 timestamp 字段"
            if ev["task_id"] == "t1":
                assert ev["user_id"] == "u"
                assert ev["session_id"] == "s1"

    @pytest.mark.asyncio
    async def test_queue_status_event_has_description(self):
        """queue_status 事件 payload 携带 description（前端排队展示依赖）。"""
        event_bus = AsyncMock()
        publishes: list[tuple] = []
        event_bus.publish = AsyncMock(side_effect=lambda t, d: publishes.append((t, d)))
        queue = TaskQueue(
            storage_manager=AsyncMock(),
            event_bus=event_bus,
            max_concurrent=1,
        )

        async def blocking_executor(entry):
            await asyncio.sleep(100)

        queue.set_executor(blocking_executor)

        await queue.submit(
            QueueEntry(task_id="t0", user_id="u", session_id="s0", description="占位")
        )
        await queue.submit(
            QueueEntry(task_id="w1", user_id="u", session_id="s1", description="排队任务1")
        )

        queue_publishes = [d for t, d in publishes if t == EventType.QUEUE_STATUS_UPDATE]
        enqueued = [d for d in queue_publishes if d.get("action") == "enqueued"]
        assert enqueued, "未发布 enqueued 事件"
        assert enqueued[0]["task_id"] == "w1"
        assert enqueued[0]["description"] == "排队任务1"
        assert "position" in enqueued[0]

        # updated 事件携带修改后的描述与会话内位次
        assert await queue.update_waiting_task("w1", "新描述")
        queue_publishes = [d for t, d in publishes if t == EventType.QUEUE_STATUS_UPDATE]
        updated = [d for d in queue_publishes if d.get("action") == "updated"]
        assert updated and updated[0]["description"] == "新描述"
        assert updated[0]["position"] == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
