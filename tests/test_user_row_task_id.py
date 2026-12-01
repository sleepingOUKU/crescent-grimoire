"""用户行携带 task_id（会话单元流 User(T) 的落盘形态）。

游标按 ``task_id`` 反查该任务的 User 行，因此用户行先于任务创建落盘时，
task_id 必须由 ``_ensure_task_id()`` 预分配。见 docs/审查与方案/上下文压缩目标形态.md §2。
"""

from __future__ import annotations

import pytest

from crescent.models.message import ChannelMessage
from crescent.routing.session_manager import SessionManager


class _MsgStoreStub:
    """只实现 MessageStoreMixin 用到的三个存储方法。"""

    def __init__(self, workspaces: dict | None = None) -> None:
        self.appended: list[tuple[str, dict]] = []
        self.session_updates: list[tuple[str, dict]] = []
        self._ws = workspaces or {}

    async def append_session_message(self, session_id: str, message: dict) -> None:
        self.appended.append((session_id, message))

    async def increment_message_count(self, session_id: str) -> None:
        pass

    async def update_session(self, session_id: str, data: dict) -> None:
        self.session_updates.append((session_id, data))

    async def get_workspace(self, workspace_id: str):
        return self._ws.get(workspace_id)


def _make_sm(storage: _MsgStoreStub | None = None) -> SessionManager:
    sm = SessionManager.__new__(SessionManager)
    sm._config_manager = None
    sm._storage = storage if storage is not None else _MsgStoreStub()
    return sm


def _message(**overrides) -> ChannelMessage:
    kwargs = {
        "channel_type": "web",
        "user_id": "u1",
        "session_id": "s1",
        "content": "你好",
        "workspace_id": "default",
    }
    kwargs.update(overrides)
    return ChannelMessage(**kwargs)


class TestEnsureTaskId:
    def test_allocates_and_memoizes(self):
        sm = _make_sm()
        message = _message()
        first = sm._ensure_task_id(message)
        assert first
        assert message.metadata["task_id"] == first
        # 幂等：第二次调用不再生成新 ID
        assert sm._ensure_task_id(message) == first

    def test_keeps_existing_id(self):
        sm = _make_sm()
        message = _message(metadata={"task_id": "t-fixed"})
        assert sm._ensure_task_id(message) == "t-fixed"


class TestSaveMessageTaskId:
    @pytest.mark.asyncio
    async def test_writes_task_id_when_present(self):
        store = _MsgStoreStub()
        sm = _make_sm(store)
        message = _message(metadata={"task_id": "t-1"})
        await sm._save_message(message)
        assert store.appended[0][1]["task_id"] == "t-1"

    @pytest.mark.asyncio
    async def test_omits_task_id_when_absent(self):
        """斜杠指令等不创建任务的消息不应带 task_id。"""
        store = _MsgStoreStub()
        sm = _make_sm(store)
        await sm._save_message(_message())
        assert "task_id" not in store.appended[0][1]


class TestCreateUserTaskReusesId:
    @pytest.mark.asyncio
    async def test_reuses_preallocated_id(self):
        sm = _make_sm(_MsgStoreStub({"default": {"compression_mode": "task"}}))
        message = _message()
        expected = sm._ensure_task_id(message)
        task = await sm._create_user_task(message, "打个招呼")
        assert task.task_id == expected

    @pytest.mark.asyncio
    async def test_generates_when_not_preallocated(self):
        sm = _make_sm(_MsgStoreStub({"default": {}}))
        task = await sm._create_user_task(_message(), "打个招呼")
        assert task.task_id
        assert task.task_id != ""
