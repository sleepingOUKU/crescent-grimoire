"""Sub-Agent 单元测试。

测试范围:
- StorageManager 子任务嵌套路径解析
- StorageManager list_sub_tasks / list_tasks 过滤
- TaskAgent 子任务持久化（_run_sub_task、_execute_loop 无 is_sub_task）
- 死代码清理验证（sub_task_agent.py、sub_agent_tools.py 已删除）
- ContextManager 子 Agent 上下文检测
- BasePlugin 钩子方法
- WSEventBridge 子 Agent 事件订阅
- EventBus 事件类型
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from crescent.core.event_bus import EventBus, EventType
from crescent.models.task import AgentLoop, Task, TaskStatus

# ═══════════════════════════════════════════════════════════════════════════════
# StorageManager 子任务路径
# ═══════════════════════════════════════════════════════════════════════════════

class TestStorageSubTaskPaths:
    """StorageManager 子任务嵌套路径测试。

    任务元数据已由 meta db 承载（不再有 task.json 路径），此处只覆盖仍然
    落文件的 task_loop.jsonl 路径解析。
    """

    def test_resolve_task_loop_path_regular(self):
        """普通任务 loop 路径"""
        from crescent.storage.storage_manager import StorageManager
        task = Task(task_id="task_001", workspace_id="ws1")
        path = StorageManager._resolve_task_loop_path(task)
        assert path == "workspaces/ws1/tasks/task_001/task_loop.jsonl"

    def test_resolve_task_loop_path_sub_task(self):
        """子任务 loop 路径"""
        from crescent.storage.storage_manager import StorageManager
        task = Task(
            task_id="task_001__sub_agent_1",
            workspace_id="ws1",
            parent_id="task_001",
        )
        path = StorageManager._resolve_task_loop_path(task)
        assert path == "workspaces/ws1/tasks/task_001/sub_tasks/agent_1/task_loop.jsonl"

    def test_resolve_task_loop_path_uses_workspace_id(self):
        """workspace_id 直接决定目录（无 default 兜底）"""
        from crescent.storage.storage_manager import StorageManager
        task = Task(task_id="task_001", workspace_id="ws_custom")
        path = StorageManager._resolve_task_loop_path(task)
        assert path == "workspaces/ws_custom/tasks/task_001/task_loop.jsonl"

        sub = Task(
            task_id="task_001__sub_agent_1",
            workspace_id="ws_custom",
            parent_id="task_001",
        )
        path = StorageManager._resolve_task_loop_path(sub)
        assert path == "workspaces/ws_custom/tasks/task_001/sub_tasks/agent_1/task_loop.jsonl"

    def test_resolve_task_loop_path_sub_task_no_underscore(self):
        """子任务 task_id 不含 __sub_ 时使用完整 task_id 作为 sub_id"""
        from crescent.storage.storage_manager import StorageManager
        task = Task(
            task_id="custom_sub_id",
            workspace_id="ws1",
            parent_id="task_001",
        )
        path = StorageManager._resolve_task_loop_path(task)
        assert path == "workspaces/ws1/tasks/task_001/sub_tasks/custom_sub_id/task_loop.jsonl"

    def test_task_loop_path_by_id(self):
        """按 (workspace_id, task_id) 直解析 loop 路径（无需先读任务）"""
        from crescent.storage.storage_manager import StorageManager
        assert (
            StorageManager._task_loop_path_by_id("ws1", "task_001")
            == "workspaces/ws1/tasks/task_001/task_loop.jsonl"
        )
        assert (
            StorageManager._task_loop_path_by_id("ws1", "task_001__sub_agent_1")
            == "workspaces/ws1/tasks/task_001/sub_tasks/agent_1/task_loop.jsonl"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# StorageManager list_tasks 过滤
# ═══════════════════════════════════════════════════════════════════════════════

class TestStorageSubTaskFiltering:
    """StorageManager 子任务过滤测试（任务元数据由 meta db 承载）。"""

    @staticmethod
    async def _seeded_manager():
        from crescent.storage.in_memory_stores import (
            InMemoryAppendStore,
            InMemoryStateStore,
        )
        from crescent.storage.storage_manager import StorageManager

        sm = StorageManager(
            InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://test"
        )
        await sm.save_task(
            Task(task_id="task_001", workspace_id="ws1", user_id="user1",
                 status=TaskStatus.COMPLETED)
        )
        for sub in ("agent_1", "agent_2"):
            await sm.save_task(
                Task(
                    task_id=f"task_001__sub_{sub}",
                    workspace_id="ws1",
                    user_id="user1",
                    status=TaskStatus.COMPLETED,
                    parent_id="task_001",
                )
            )
        return sm

    @pytest.mark.asyncio
    async def test_list_tasks_excludes_sub_tasks_by_default(self):
        """list_tasks 默认不包含子任务。"""
        sm = await self._seeded_manager()
        results = await sm.list_tasks("user1")
        assert len(results) == 1
        assert results[0].task_id == "task_001"

    @pytest.mark.asyncio
    async def test_list_tasks_includes_sub_tasks_when_requested(self):
        """include_sub_tasks=True 时包含子任务。"""
        sm = await self._seeded_manager()
        results = await sm.list_tasks("user1", include_sub_tasks=True)
        assert len(results) == 3
        assert {t.task_id for t in results} == {
            "task_001",
            "task_001__sub_agent_1",
            "task_001__sub_agent_2",
        }

    @pytest.mark.asyncio
    async def test_list_sub_tasks(self):
        """list_sub_tasks 只返回指定父任务的子任务。"""
        sm = await self._seeded_manager()
        await sm.save_task(
            Task(task_id="task_002", workspace_id="ws1", user_id="user1",
                 status=TaskStatus.COMPLETED)
        )
        await sm.save_task(
            Task(
                task_id="task_002__sub_agent_9",
                workspace_id="ws1",
                user_id="user1",
                status=TaskStatus.COMPLETED,
                parent_id="task_002",
            )
        )

        results = await sm.list_sub_tasks("task_001", "ws1")
        assert len(results) == 2
        sub_ids = {t.task_id for t in results}
        assert sub_ids == {"task_001__sub_agent_1", "task_001__sub_agent_2"}


# ═══════════════════════════════════════════════════════════════════════════════
# TaskAgent 子任务持久化
# ═══════════════════════════════════════════════════════════════════════════════

class TestTaskAgentSubTaskPersistence:
    """TaskAgent 子任务持久化测试。"""

    def test_execute_loop_no_is_sub_task_param(self):
        """_execute_loop_stream 不再有 is_sub_task 参数。"""
        import inspect

        from crescent.execution.task_agent import TaskAgent
        sig = inspect.signature(TaskAgent._execute_loop_stream)
        assert "is_sub_task" not in sig.parameters

    def test_sub_agent_tools_module_removed(self):
        """sub_agent_tools.py 不存在。"""
        import importlib
        with pytest.raises(ImportError):
            importlib.import_module("crescent.capability.tool.sub_agent_tools")

    def test_sub_task_agent_module_removed(self):
        """sub_task_agent.py 不存在。"""
        import importlib
        with pytest.raises(ImportError):
            importlib.import_module("crescent.execution.sub_task_agent")

    @pytest.mark.asyncio
    async def test_run_sub_task_saves_initial_state(self):
        """_run_sub_task 子任务初始 RUNNING 状态被保存（execute_stream 内持久化）。"""

        storage = AsyncMock()
        agent = self._make_task_agent(storage=storage)
        parent = Task(task_id="parent_001", user_id="u1", session_id="s1",
                      workspace_id="ws1", description="父任务")

        loop_obj = AgentLoop(loop_id="l1", loop_index=0,
                             thinking={"thinking": "done", "result": "子任务完成"},
                             token_usage=10)
        agent._event_bus.publish = AsyncMock()

        async def fake_execute_stream(task, cancel_event=None):
            task.status = TaskStatus.RUNNING
            await storage.save_task(task)
            yield {"type": "_loop_result", "_loop": loop_obj}
            task.status = TaskStatus.COMPLETED
            task.result = "子任务完成"
            await storage.save_task(task)
            yield {"type": "done", "content": "子任务完成"}

        agent.execute_stream = fake_execute_stream

        # 捕获每次 save_task 调用时的状态快照
        status_snapshots: list[str] = []

        async def capture_save(task):
            status_snapshots.append(task.status.value if hasattr(task.status, 'value') else str(task.status))

        storage.save_task = AsyncMock(side_effect=capture_save)

        await agent._run_sub_task(parent, "子任务目标", "agent_1", "父快照", 60, 3)

        # save_task 被多次调用（初始 RUNNING + 最终 COMPLETED）
        assert len(status_snapshots) >= 2

        # 第一次调用应是 RUNNING 状态
        assert status_snapshots[0] == "running"

        # 最后一次应是 COMPLETED
        assert status_snapshots[-1] == "completed"

    @pytest.mark.asyncio
    async def test_run_sub_task_saves_final_state(self):
        """_run_sub_task 保存子任务最终 COMPLETED 状态。"""

        storage = AsyncMock()
        agent = self._make_task_agent(storage=storage)
        parent = Task(task_id="parent_001", user_id="u1", session_id="s1",
                      workspace_id="ws1", description="父任务")

        loop_obj = AgentLoop(loop_id="l1", loop_index=0,
                             thinking={"thinking": "done", "result": "子任务完成"},
                             token_usage=10)
        agent._event_bus.publish = AsyncMock()

        async def fake_execute_stream(task, cancel_event=None):
            task.status = TaskStatus.RUNNING
            await storage.save_task(task)
            yield {"type": "_loop_result", "_loop": loop_obj}
            task.status = TaskStatus.COMPLETED
            task.result = "子任务完成"
            await storage.save_task(task)
            yield {"type": "done", "content": "子任务完成"}

        agent.execute_stream = fake_execute_stream

        # 捕获每次 save_task 的状态和 result
        snapshots: list[tuple[str, str | None]] = []

        async def capture_save(task):
            snapshots.append((task.status.value if hasattr(task.status, 'value') else str(task.status), task.result))

        storage.save_task = AsyncMock(side_effect=capture_save)

        result = await agent._run_sub_task(parent, "子任务目标", "agent_1", "父快照", 60, 3)

        assert result["success"] is True

        # 最后一次保存应是 COMPLETED + 正确的 result
        final_status, final_result = snapshots[-1]
        assert final_status == "completed"
        assert final_result == "子任务完成"

    def _make_task_agent(self, storage=None):
        """创建测试用 TaskAgent。"""
        from crescent.execution.task_agent import TaskAgent
        return TaskAgent(
            llm_engine=AsyncMock(),
            context_manager=AsyncMock(),
            context_pipeline=AsyncMock(),
            tool_manager=MagicMock(),
            plugin_manager=AsyncMock(),
            task_registry=MagicMock(),
            storage_manager=storage or AsyncMock(),
            event_bus=AsyncMock(),
        )

    @pytest.mark.asyncio
    async def test_run_sub_task_forwards_stream_events(self):
        """_run_sub_task 通过 SUB_AGENT_STREAM 转发子流式事件（内部事件不外发）。"""
        storage = AsyncMock()
        agent = self._make_task_agent(storage=storage)
        parent = Task(task_id="parent_001", user_id="u1", session_id="s1",
                      workspace_id="ws1", description="父任务")

        loop_obj = AgentLoop(loop_id="l1", loop_index=0,
                             thinking={"thinking": "done", "result": "子任务完成"})

        async def fake_stream(task, cancel_event=None):
            yield {"type": "segment_open", "kind": "thinking", "seg_id": 0}
            yield {"type": "token", "content": "思考中", "seg_id": 0}
            yield {"type": "segment_close", "seg_id": 0}
            yield {"type": "tool_start", "tool": "web_search"}
            yield {"type": "tool_end", "tool": "web_search", "success": True}
            yield {"type": "_loop_result", "_loop": loop_obj}
            yield {"type": "done", "content": "子任务完成"}

        agent.execute_stream = fake_stream

        published: list = []

        async def capture_publish(evt_type, data=None):
            published.append((evt_type, data))

        agent._event_bus.publish = AsyncMock(side_effect=capture_publish)

        result = await agent._run_sub_task(parent, "子任务目标", "agent_1", "父快照", 60, 3)
        assert result["success"] is True

        stream_events = [d for t, d in published if t == EventType.SUB_AGENT_STREAM]
        forwarded_types = [e["event"]["type"] for e in stream_events]
        # 只转发展示类事件，done/_loop_result 等内部事件不外发
        assert forwarded_types == ["segment_open", "token", "segment_close", "tool_start", "tool_end"]
        # 每个转发事件携带定位四元组（sub_id + 父任务 + 会话 + 父任务轮次）
        for e in stream_events:
            assert e["sub_id"] == "agent_1"
            assert e["parent_task_id"] == "parent_001"
            assert e["session_id"] == "s1"
            assert e["loop_index"] == 0

        # PROGRESS 事件：loop_index 为父任务轮次（批次定位），iteration 为子任务自身迭代数，
        # 二者不可混淆（旧实现局部计数器遮蔽参数导致 loop_index 语义错误）
        progress_events = [d for t, d in published if t == EventType.SUB_AGENT_PROGRESS]
        assert len(progress_events) == 1
        assert progress_events[0]["loop_index"] == 0
        assert progress_events[0]["iteration"] == 1

        # END 事件：loops_count 为子任务自身轮次，loop_index 为父任务轮次
        end_events = [d for t, d in published if t == EventType.SUB_AGENT_END]
        assert len(end_events) == 1
        assert end_events[0]["loops_count"] == 1
        assert end_events[0]["loop_index"] == 0


# ═══════════════════════════════════════════════════════════════════════════════
# TaskAgent 内部方法
# ═══════════════════════════════════════════════════════════════════════════════

class TestTaskAgentSubTaskInternals:
    """TaskAgent 子任务内部方法测试。"""

    def test_get_task_depth_root(self):
        """根任务深度为 0。"""
        from crescent.execution.task_agent import TaskAgent
        task = Task(task_id="task_001", workspace_id="ws1")
        assert TaskAgent._get_task_depth(task) == 0

    def test_get_task_depth_sub(self):
        """一级子任务深度为 1。"""
        from crescent.execution.task_agent import TaskAgent
        task = Task(task_id="task_001__sub_agent_1", workspace_id="ws1")
        assert TaskAgent._get_task_depth(task) == 1

    def test_get_task_depth_nested(self):
        """二级子任务深度为 2（虽然实际会被深度限制阻止）。"""
        from crescent.execution.task_agent import TaskAgent
        task = Task(task_id="task_001__sub_a__sub_b", workspace_id="ws1")
        assert TaskAgent._get_task_depth(task) == 2

    def test_build_parent_snapshot(self):
        """_build_parent_snapshot 生成包含父任务描述的快照。"""
        from crescent.execution.task_agent import TaskAgent
        parent = Task(
            task_id="parent",
            workspace_id="ws1",
            description="分析代码文件",
            agent_loops=[
                AgentLoop(loop_index=0, thinking={"thinking": "分析中"}, execute={"tool_name": "file_read", "tool_result": "文件内容"}),
            ],
        )
        snapshot = TaskAgent._build_parent_snapshot(parent)
        assert "分析代码文件" in snapshot
        assert "file_read" in snapshot

    def test_format_batch_sub_task_feedback(self):
        """_format_batch_sub_task_feedback 格式化批量结果。"""
        from crescent.execution.task_agent import TaskAgent
        results = [
            {"sub_id": "a", "goal": "查询A", "success": True, "summary": "结果A", "loops": 2, "tokens": 50, "elapsed_ms": 1000},
            {"sub_id": "b", "goal": "查询B", "success": False, "error": "超时", "summary": "", "loops": 1, "tokens": 20, "elapsed_ms": 5000},
        ]
        feedback = TaskAgent._format_batch_sub_task_feedback(results)
        assert "1/2" in feedback
        assert "查询A" in feedback
        assert "超时" in feedback


# ═══════════════════════════════════════════════════════════════════════════════
# EventBus 事件类型
# ═══════════════════════════════════════════════════════════════════════════════

class TestEventBusEvents:
    """EventBus 子 Agent 事件类型测试。"""
    def test_event_types_exist(self):
        assert hasattr(EventType, 'SUB_AGENT_START')
        assert hasattr(EventType, 'SUB_AGENT_PROGRESS')
        assert hasattr(EventType, 'SUB_AGENT_END')
        assert hasattr(EventType, 'SUB_AGENTS_BATCH_START')
        assert hasattr(EventType, 'SUB_AGENTS_BATCH_END')
        assert hasattr(EventType, 'SUB_AGENT_STREAM')

    def test_event_values(self):
        assert EventType.SUB_AGENT_START.value == 'sub_agent_start'
        assert EventType.SUB_AGENT_END.value == 'sub_agent_end'
        assert EventType.SUB_AGENTS_BATCH_START.value == 'sub_agents_batch_start'
        assert EventType.SUB_AGENT_STREAM.value == 'sub_agent_stream'


# ═══════════════════════════════════════════════════════════════════════════════
# WSEventBridge
# ═══════════════════════════════════════════════════════════════════════════════

class TestWSEventBridgeSubAgent:
    """WSEventBridge 子 Agent 事件桥接测试。"""
    @pytest.mark.asyncio
    async def test_sub_agent_events_registered(self):
        from crescent.web.websocket import WebSocketManager
        from crescent.web.ws_event_bridge import setup_ws_event_bridge
        event_bus = EventBus()
        ws_mgr = WebSocketManager()
        setup_ws_event_bridge(event_bus, ws_mgr)
        for evt_type in [
            EventType.SUB_AGENT_START, EventType.SUB_AGENT_PROGRESS,
            EventType.SUB_AGENT_END, EventType.SUB_AGENTS_BATCH_START,
            EventType.SUB_AGENTS_BATCH_END, EventType.SUB_AGENT_STREAM,
        ]:
            subs = event_bus.get_subscribers(evt_type)
            assert len(subs) > 0


# ═══════════════════════════════════════════════════════════════════════════════
# BasePlugin 钩子
# ═══════════════════════════════════════════════════════════════════════════════

class TestBasePluginHooks:
    """BasePlugin 子 Agent 钩子方法测试。"""
    def test_hooks_exist(self):
        from crescent.capability.extension.base_plugin import BasePlugin
        cls = type('TestPlugin', (BasePlugin,), {'name': 'test', 'description': 'test'})
        plugin = cls()
        assert hasattr(plugin, 'on_sub_agent_start')
        assert hasattr(plugin, 'on_sub_agent_end')

    @pytest.mark.asyncio
    async def test_hooks_default_passthrough(self):
        from crescent.capability.extension.base_plugin import BasePlugin, HookContext
        cls = type('TestPlugin', (BasePlugin,), {'name': 'test', 'description': 'test'})
        plugin = cls()
        ctx = HookContext(data={'sub_id': 's1'})
        result = await plugin.on_sub_agent_start(ctx)
        assert result.data['sub_id'] == 's1'


# ═══════════════════════════════════════════════════════════════════════════════
# ContextManager 子 Agent 上下文
# ═══════════════════════════════════════════════════════════════════════════════

class TestContextManagerSubAgent:
    """ContextManager 子 Agent 上下文注入测试。"""
    def test_sub_agent_metadata_detection(self):
        task = Task(
            task_id='sub1', description='sub task',
            workspace_id='ws1',
            metadata={'is_sub_agent': True, 'parent_snapshot': 'parent context'},
        )
        assert task.metadata.get('is_sub_agent') is True
        assert 'parent context' in task.metadata['parent_snapshot']

    def test_spawn_sub_tasks_instruction_is_static_method(self):
        """_build_spawn_sub_tasks_instruction 是静态方法。"""
        from crescent.capability.context.context_manager import ContextManager
        instruction = ContextManager._build_spawn_sub_tasks_instruction()
        assert "spawn_sub_tasks" in instruction
        assert "子任务" in instruction


class TestSubAgentSlimContext:
    """子 Agent 轻量上下文路径测试。

    子 Agent 不组装会话级上下文（Zone C / 会话历史 / Pinned / 记忆 / Skill），
    仅保留：system（子 Agent 执行规范+工具，不加载人设）+ parent_snapshot
    + 自身 goal + 自身 loops。
    """

    @staticmethod
    def _make_manager():
        from crescent.capability.context.context_manager import ContextManager

        storage = MagicMock()
        storage.read_session_pinned = AsyncMock(
            return_value=[{"loop_index": 1, "content": "pinned结论"}]
        )
        memory_store = MagicMock()
        memory_store.version = 0
        return ContextManager(storage_manager=storage, memory_store=memory_store), storage

    @staticmethod
    def _patch_heavy_loaders(cm):
        """mock 重型加载方法，隔离 IO。"""
        from crescent.models.context import StableContext

        cm._build_stable_context = AsyncMock(return_value=StableContext(system_prompt="人设提示词"))
        cm._load_session_context = AsyncMock(
            return_value={
                "overview": "",
                "fold_records": [],
                "prev_task_turns": [],
                "cursor": {},
            }
        )
        cm._resolve_dynamic_tools_instruction = MagicMock(return_value="")
        cm._process_images = AsyncMock(side_effect=lambda msgs: msgs)

    @pytest.mark.asyncio
    async def test_sub_agent_skips_session_level_context(self):
        cm, storage = self._make_manager()
        self._patch_heavy_loaders(cm)

        task = Task(
            task_id="parent_001__sub_0_agent_1",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="子任务目标",
            metadata={"is_sub_agent": True, "parent_snapshot": "父任务背景快照"},
        )
        ctx = await cm.build(task)

        # 轻量路径：跳过会话上下文加载，StableContext 走 slim 构建
        cm._load_session_context.assert_not_called()
        assert cm._build_stable_context.await_args.kwargs.get("slim") is True

        text = "\n".join(m.text_content for m in ctx.messages)
        # 保留：parent_snapshot + 自身 goal
        assert "父任务背景快照" in text
        assert "子任务目标" in text
        # goal 带任务边界标注，避免子 Agent 被父任务快照带偏扩大范围
        assert "【你的任务】" in text
        # 跳过：Pinned（会话级）与会话历史
        storage.read_session_pinned.assert_not_called()
        assert "pinned结论" not in text
        assert "会话历史" not in text

    @pytest.mark.asyncio
    async def test_root_task_keeps_full_context_path(self):
        cm, storage = self._make_manager()
        self._patch_heavy_loaders(cm)

        task = Task(
            task_id="parent_001",
            user_id="u1",
            session_id="s1",
            workspace_id="ws1",
            description="主任务",
        )
        await cm.build(task)

        # 主任务仍走全量路径
        cm._load_session_context.assert_awaited_once()
        assert cm._build_stable_context.await_args.kwargs.get("slim") is False
