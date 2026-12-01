"""
storage 层测试 — FileStateStore, FileAppendStore, StorageManager.

测试范围: 存储层所有已实现功能
依赖: tempfile (临时目录)
"""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from crescent.storage.file_stores import FileAppendStore, FileStateStore
from crescent.storage.storage_manager import StorageManager


# ── Fixtures ──


@pytest.fixture
def data_dir():
    """创建临时数据目录。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def state_store(data_dir):
    """创建 FileStateStore 实例。"""
    return FileStateStore(str(data_dir))


@pytest.fixture
def append_store(data_dir):
    """创建 FileAppendStore 实例。"""
    return FileAppendStore(str(data_dir))


@pytest.fixture
def storage_manager(data_dir):
    """创建 StorageManager 实例。"""
    state = FileStateStore(str(data_dir))
    append = FileAppendStore(str(data_dir))
    return StorageManager(state, append, base_dir=str(data_dir))


# ── FileStateStore 测试 ──


class TestFileStateStore:
    """FileStateStore 测试用例。"""

    @pytest.mark.asyncio
    async def test_write_and_read(self, state_store):
        """测试写入和读取状态文件。"""
        test_data = {"key": "value", "nested": {"a": 1}}
        file_path = "test.json"

        await state_store.write(file_path, test_data)
        result = await state_store.read(file_path)

        assert result["key"] == "value"
        assert result["nested"]["a"] == 1

    @pytest.mark.asyncio
    async def test_write_atomic(self, state_store):
        """测试原子写入 (tmp + replace)。"""
        test_data = {"test": "atomic"}
        file_path = "atomic_test.json"

        await state_store.write(file_path, test_data)

        # 检查 .tmp 文件已被替换
        assert not (Path(state_store._base) / "atomic_test.json.tmp").exists()
        assert (Path(state_store._base) / file_path).exists()

    @pytest.mark.asyncio
    async def test_read_nonexistent(self, state_store):
        """测试读取不存在的文件。"""
        result = await state_store.read("nonexistent.json")
        assert result is None

    @pytest.mark.asyncio
    async def test_exists(self, state_store):
        """测试检查文件是否存在。"""
        file_path = "exists_test.json"
        assert not await state_store.exists(file_path)

        await state_store.write(file_path, {"test": "exists"})
        assert await state_store.exists(file_path)

    @pytest.mark.asyncio
    async def test_delete(self, state_store):
        """测试删除文件。"""
        file_path = "delete_test.json"
        await state_store.write(file_path, {"test": "delete"})

        await state_store.delete(file_path)
        assert not await state_store.exists(file_path)

    @pytest.mark.asyncio
    async def test_list_files(self, state_store):
        """测试列出目录中的文件。"""
        await state_store.write("file1.json", {"f": 1})
        await state_store.write("file2.json", {"f": 2})

        files = await state_store.list_files("")
        assert len(files) == 2
        assert "file1.json" in files
        assert "file2.json" in files

    @pytest.mark.asyncio
    async def test_update_existing(self, state_store):
        """测试更新已有文件。"""
        file_path = "update_test.json"
        await state_store.write(file_path, {"count": 1})

        await state_store.write(file_path, {"count": 2})
        result = await state_store.read(file_path)

        assert result["count"] == 2


# ── FileAppendStore 测试 ──


class TestFileAppendStore:
    """FileAppendStore 测试用例。"""

    @pytest.mark.asyncio
    async def test_append_and_read_all(self, append_store):
        """测试追加记录和读取所有记录。"""
        file_path = "test.jsonl"
        record1 = {"ts": "2026-01-01", "data": "record1"}
        record2 = {"ts": "2026-01-02", "data": "record2"}

        await append_store.append(file_path, record1)
        await append_store.append(file_path, record2)

        records = await append_store.read_all(file_path)
        assert len(records) == 2
        assert records[0]["data"] == "record1"
        assert records[1]["data"] == "record2"

    @pytest.mark.asyncio
    async def test_append_many(self, append_store):
        """测试批量追加记录。"""
        file_path = "batch_test.jsonl"
        records = [{"id": i} for i in range(10)]

        await append_store.append_many(file_path, records)

        result = await append_store.read_all(file_path)
        assert len(result) == 10

    @pytest.mark.asyncio
    async def test_read_last_n(self, append_store):
        """测试读取最后 N 条记录。"""
        file_path = "last_n_test.jsonl"
        records = [{"id": i} for i in range(20)]
        await append_store.append_many(file_path, records)

        last_5 = await append_store.read_last(file_path, 5)
        assert len(last_5) == 5
        assert last_5[0]["id"] == 15
        assert last_5[-1]["id"] == 19

    @pytest.mark.asyncio
    async def test_read_filtered(self, append_store):
        """测试过滤读取记录。"""

        def predicate(record):
            return record.get("type") == "task"

        file_path = "filter_test.jsonl"
        records = [
            {"type": "task", "id": 1},
            {"type": "chat", "id": 2},
            {"type": "task", "id": 3},
        ]
        await append_store.append_many(file_path, records)

        filtered = await append_store.read_filtered(file_path, predicate)
        assert len(filtered) == 2
        assert all(r["type"] == "task" for r in filtered)

    @pytest.mark.asyncio
    async def test_count_lines(self, append_store):
        """测试统计行数。"""
        file_path = "count_test.jsonl"
        records = [{"id": i} for i in range(15)]
        await append_store.append_many(file_path, records)

        count = await append_store.count_lines(file_path)
        assert count == 15


# ── StorageManager 测试 ──


class TestStorageManager:
    """StorageManager 测试用例。"""

    @pytest.mark.asyncio
    async def test_create_and_get_workspace(self, storage_manager):
        """测试创建和获取工作空间。"""
        await storage_manager.create_workspace(
            workspace_id="test_ws",
            user_id="user1",
            name="测试工作区",
            description="用于测试",
            is_default=False,
        )

        ws = await storage_manager.get_workspace("test_ws")
        assert ws is not None
        assert ws["name"] == "测试工作区"
        assert ws["user_id"] == "user1"

    @pytest.mark.asyncio
    async def test_list_workspaces(self, storage_manager):
        """测试列出工作空间。"""
        await storage_manager.create_workspace("ws1", "user1", "工作区1")
        await storage_manager.create_workspace("ws2", "user1", "工作区2")

        workspaces = await storage_manager.list_workspaces("user1")
        assert len(workspaces) == 2

    @pytest.mark.asyncio
    async def test_create_and_get_session(self, storage_manager):
        """测试创建和获取会话。"""
        session_id = "session_001"
        await storage_manager.update_session(
            session_id,
            {"session_id": session_id, "user_id": "user1", "channel_type": "web"},
        )

        session = await storage_manager.get_session(session_id)
        assert session is not None
        assert session["user_id"] == "user1"
        assert session["channel_type"] == "web"

    @pytest.mark.asyncio
    async def test_append_and_get_messages(self, storage_manager):
        """测试追加和获取会话消息。"""
        session_id = "session_001"
        await storage_manager.update_session(
            session_id,
            {"session_id": session_id, "user_id": "user1", "channel_type": "web"},
        )

        await storage_manager.append_session_message(
            session_id,
            {"ts": "2026-01-01T10:00:00", "role": "user", "content": "你好"},
        )
        await storage_manager.append_session_message(
            session_id,
            {"ts": "2026-01-01T10:00:01", "role": "assistant", "content": "你好！"},
        )

        messages = await storage_manager.get_recent_messages(session_id, 10)
        assert len(messages) == 2
        assert messages[0]["role"] == "user"
        assert messages[1]["role"] == "assistant"

    @pytest.mark.asyncio
    async def test_get_recent_messages_limit(self, storage_manager):
        """测试获取最近消息的限制。"""
        session_id = "session_001"
        await storage_manager.update_session(
            session_id,
            {"session_id": session_id, "user_id": "user1", "channel_type": "web"},
        )

        for i in range(20):
            await storage_manager.append_session_message(
                session_id,
                {"ts": f"2026-01-01T{i:02}:00:00", "role": "user", "content": f"消息 {i}"},
            )

        messages = await storage_manager.get_recent_messages(session_id, 5)
        assert len(messages) == 5

    @pytest.mark.asyncio
    async def test_save_and_load_task(self, storage_manager):
        """测试保存和加载任务。"""
        from crescent.models.task import Task, TaskStatus

        task = Task(
            task_id="task_001",
            workspace_id="user1",
            user_id="user1",
            session_id="session_001",
            description="测试任务",
            status=TaskStatus.RUNNING,
        )

        await storage_manager.save_task(task)
        loaded = await storage_manager.get_task("task_001", "user1")

        assert loaded is not None
        assert loaded.task_id == "task_001"
        assert loaded.description == "测试任务"

    @pytest.mark.asyncio
    async def test_append_task_event(self, storage_manager):
        """测试追加任务事件。"""
        from crescent.models.task import Task, TaskStatus

        task = Task(
            task_id="task_002",
            workspace_id="user1",
            user_id="user1",
            session_id="session_001",
            description="测试任务2",
            status=TaskStatus.RUNNING,
        )
        await storage_manager.save_task(task)

        event = {"ts": "2026-01-01T10:00:00", "loop_index": 1, "phase": "tool_call"}
        await storage_manager.append_task_event(task, event)

        # 验证事件被追加 (通过检查文件存在性)
        data_dir = Path(storage_manager._base_dir)
        task_loop_path = data_dir / "workspaces" / "user1" / "tasks" / "task_002" / "task_loop.jsonl"
        assert task_loop_path.exists()

    @pytest.mark.asyncio
    async def test_workspace_with_persona(self, storage_manager):
        """测试创建带人设绑定的工作空间。"""
        await storage_manager.create_workspace(
            workspace_id="expert_ws",
            user_id="user1",
            name="编程专家",
            description="编程相关任务",
            is_default=False,
            persona_id="persona-coding",
            prompt_overlay="你是一位资深程序员。",
        )

        ws = await storage_manager.get_workspace("expert_ws")
        assert ws["persona_id"] == "persona-coding"
        assert ws["prompt_overlay"] == "你是一位资深程序员。"


# ── 元数据写入的往返次数 ──


class TestMetaDBRoundTrips:
    """元数据的「写 + 回读」必须只走一次线程往返。

    背景：``_run`` 每次都要付 ``asyncio.to_thread`` 派发 + 取锁的开销（实测约
    36 µs），而 SQL 本身只要约 4 µs —— 往返次数才是成本。``update_session``
    曾经走两次 ``_run``（写一次、读一次）、``update_workspace`` 走三次。
    这两条用例把「不许退回多次往返」钉住。
    """

    @staticmethod
    def _spy_runs(meta):
        """记录 ``_meta._run`` 调用，返回被调用函数名列表。"""
        original = meta._run
        calls: list[str] = []

        async def spy(fn, *args):
            calls.append(getattr(fn, "__name__", repr(fn)))
            return await original(fn, *args)

        meta._run = spy
        return calls

    @pytest.mark.asyncio
    async def test_update_session_single_round_trip(self, storage_manager):
        """局部更新会话：写入与回读在一次 _run 内完成。"""
        await storage_manager.update_session(
            "s1", {"session_id": "s1", "user_id": "user1", "message_count": 3}
        )

        calls = self._spy_runs(storage_manager._meta)
        await storage_manager.update_session("s1", {"last_active_at": "2026-01-02T00:00:00"})

        assert calls == ["_patch_row"], calls
        session = await storage_manager.get_session("s1")
        assert session["last_active_at"] == "2026-01-02T00:00:00"
        assert session["message_count"] == 3  # 单列更新不动其他列

    @pytest.mark.asyncio
    async def test_update_workspace_single_round_trip(self, storage_manager):
        """局部更新工作区：存在性判断、写入、回读同在一次 _run 内。"""
        await storage_manager.create_workspace("ws1", "user1", "工作区1")

        calls = self._spy_runs(storage_manager._meta)
        updated = await storage_manager.update_workspace("ws1", {"name": "改名了"})

        assert calls == ["_patch_row"], calls
        assert updated["name"] == "改名了"

    @pytest.mark.asyncio
    async def test_update_workspace_missing_returns_none(self, storage_manager):
        """工作区不存在时返回 None（不隐式创建），且同样只走一次往返。"""
        calls = self._spy_runs(storage_manager._meta)

        assert await storage_manager.update_workspace("nope", {"name": "x"}) is None
        assert calls == ["_patch_row"], calls
        assert await storage_manager.get_workspace("nope") is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
