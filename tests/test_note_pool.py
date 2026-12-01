"""NOTE 池测试。

方案（2026-10-09 更新，2026-10-10 补持久化）：
  1. NOTE 随 agentloop 落盘 task_loop.jsonl，并写入会话级 NOTE 池；
  2. NOTE 跨任务持久，由 LLM 用 pin_replace + FIFO 维护（不再是任务切换即清空）；
  3. 池持久化到 sessions/<sid>/pinned.json，重启/换实例后仍在；/clear 清空；
  4. 池只渲染在上下文尾部（tail）；
  5. 普通上下文/历史回灌不再组装 NOTE（避免污染前缀缓存）。
"""

from unittest.mock import MagicMock

import pytest

from crescent.capability.context.strategies.task import TaskContextStrategy
from crescent.capability.context.context_manager import ContextManager
from crescent.core.tool_dialects import DialectRegistry
from crescent.models.context import CompressionConfig, ContextPlan, ContextUnit
from crescent.models.task import Task
from crescent.storage.in_memory_stores import InMemoryAppendStore, InMemoryStateStore
from crescent.storage.storage_manager import StorageManager


def _manager(max_notes: int = 10) -> ContextManager:
    storage = StorageManager(InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://test")
    cm = ContextManager(storage_manager=storage, memory_store=MagicMock())
    cm._config = CompressionConfig(pinned_max_count=max_notes)
    cm._memory_store.version = 0
    return cm


def _task(task_id: str, session_id: str = "s1") -> Task:
    return Task(
        task_id=task_id,
        workspace_id="ws1",
        user_id="u1",
        session_id=session_id,
        description="任务描述",
    )


class TestNotePool:
    """池的写入 / 替换 / FIFO / 跨任务持久 / 落盘持久化。"""

    @pytest.mark.asyncio
    async def test_append_and_render(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "结论A")
        await cm.append_note("s1", "t1", 2, "结论B")

        pool = cm._note_pools["s1"]
        assert [e["content"] for e in pool] == ["结论A", "结论B"]
        rendered = cm._render_note_pool_block(pool)
        assert "NOTE 池 2/10" in rendered
        assert "0. [Loop 1] 结论A" in rendered
        assert "1. [Loop 2] 结论B" in rendered

    @pytest.mark.asyncio
    async def test_replace_in_place(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "旧结论")
        await cm.append_note("s1", "t1", 2, "结论B")
        await cm.append_note("s1", "t1", 3, "合并后的结论", replace_idx=0)

        assert [e["content"] for e in cm._note_pools["s1"]] == ["合并后的结论", "结论B"]

    @pytest.mark.asyncio
    async def test_replace_out_of_range_falls_back_to_append(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "结论A")
        await cm.append_note("s1", "t1", 2, "结论B", replace_idx=99)

        assert [e["content"] for e in cm._note_pools["s1"]] == ["结论A", "结论B"]

    @pytest.mark.asyncio
    async def test_batch_merge_shrinks_pool(self):
        """多编号 pin_replace = 批量合并（-2 +1）：并到最小编号位，其余删除。"""
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "蟹仙楼下周")
        await cm.append_note("s1", "t1", 2, "哆咪英短")
        await cm.append_note("s1", "t1", 3, "蟹 10/23 下班")

        await cm.append_note(
            "s1", "t1", 4, "蟹：10/23 下班去蟹仙楼", replace_idx=[0, 2]
        )

        assert [e["content"] for e in cm._note_pools["s1"]] == [
            "蟹：10/23 下班去蟹仙楼",
            "哆咪英短",
        ]
        assert cm._note_pools["s1"][0]["loop_index"] == 4

    @pytest.mark.asyncio
    async def test_batch_merge_ignores_out_of_range_idx(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "结论A")
        await cm.append_note("s1", "t1", 2, "结论B")

        # 9 越界被丢弃，只合并 0 → 正常原位替换，池大小不变
        await cm.append_note("s1", "t1", 3, "合并A", replace_idx=[0, 9])

        assert [e["content"] for e in cm._note_pools["s1"]] == ["合并A", "结论B"]

    @pytest.mark.asyncio
    async def test_duplicate_content_skipped(self):
        """与池中已有条目完全相同（忽略空白/尾部标点）→ 跳过，不占槽位。"""
        cm = _manager(max_notes=3)
        await cm.append_note("s1", "t1", 1, "用户养了英短猫哆咪")
        await cm.append_note("s1", "t1", 2, " 用户养了英短猫哆咪。 ")
        await cm.append_note("s1", "t1", 3, "用户养了英短猫哆咪")

        assert [e["content"] for e in cm._note_pools["s1"]] == ["用户养了英短猫哆咪"]
        assert cm._note_pools["s1"][0]["loop_index"] == 1

    @pytest.mark.asyncio
    async def test_duplicate_allowed_after_eviction(self):
        """去重只看当前池：条目被 FIFO 淘汰后，同样的内容可以重新进池。"""
        cm = _manager(max_notes=2)
        await cm.append_note("s1", "t1", 1, "结论A")
        await cm.append_note("s1", "t1", 2, "结论B")
        await cm.append_note("s1", "t1", 3, "结论C")  # 淘汰 结论A

        await cm.append_note("s1", "t1", 4, "结论A")

        assert [e["content"] for e in cm._note_pools["s1"]] == ["结论C", "结论A"]

    @pytest.mark.asyncio
    async def test_fifo_evicts_oldest_when_full(self):
        cm = _manager(max_notes=3)
        for i in range(1, 5):
            await cm.append_note("s1", "t1", i, f"结论{i}")

        assert [e["content"] for e in cm._note_pools["s1"]] == [
            "结论2",
            "结论3",
            "结论4",
        ]

    @pytest.mark.asyncio
    async def test_pool_survives_task_switch(self):
        """NOTE 池跨任务持久：同一 session 换 task_id 不清空（docs/审查与方案/上下文压缩目标形态.md §8.3）。"""
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "旧任务结论")
        await cm.append_note("s1", "t2", 1, "新任务结论")

        assert [e["content"] for e in await cm._load_note_pool("s1")] == [
            "旧任务结论",
            "新任务结论",
        ]
        assert cm._note_pools["s1"][0]["task_id"] == "t1"

    @pytest.mark.asyncio
    async def test_pool_persists_across_manager_instances(self):
        """落盘持久化：新建 ContextManager（模拟重启）仍能读回池。"""
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "结论A")
        await cm.append_note("s1", "t2", 2, "结论B", replace_idx=None)

        revived = ContextManager(storage_manager=cm._storage, memory_store=MagicMock())
        revived._config = CompressionConfig(pinned_max_count=10)

        pool = await revived._load_note_pool("s1")

        assert [(e["task_id"], e["loop_index"], e["content"]) for e in pool] == [
            ("t1", 1, "结论A"),
            ("t2", 2, "结论B"),
        ]

    @pytest.mark.asyncio
    async def test_sessions_are_isolated(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "会话1结论")
        await cm.append_note("s2", "t9", 1, "会话2结论")

        assert [e["content"] for e in cm._note_pools["s1"]] == ["会话1结论"]
        assert [e["content"] for e in cm._note_pools["s2"]] == ["会话2结论"]

    @pytest.mark.asyncio
    async def test_clear_note_pool(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "结论A")
        await cm.clear_note_pool("s1")

        assert "s1" not in cm._note_pools
        # 落盘副本一并清空：重新装载不会读回旧池
        assert await cm._load_note_pool("s1") == []


class TestTailRendering:
    """池只在尾部渲染，满员时引导 pin_replace。"""

    @pytest.mark.asyncio
    async def test_tail_contains_pool(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "关键结论X")
        dialect = DialectRegistry.get().get_dialect("native")

        tail = await cm._build_tail_message(_task("t1"), "", dialect=dialect)

        assert "关键结论（NOTE 池 1/10）" in tail
        assert "关键结论X" in tail

    @pytest.mark.asyncio
    async def test_tail_warns_when_pool_full(self):
        """池满时的提示要指向「先合并」，而不是只提 FIFO 追加（2026-10-20 去重优化）。"""
        cm = _manager(max_notes=2)
        await cm.append_note("s1", "t1", 1, "结论A")
        await cm.append_note("s1", "t1", 2, "结论B")
        dialect = DialectRegistry.get().get_dialect("native")

        tail = await cm._build_tail_message(_task("t1"), "", dialect=dialect)

        assert "NOTE 池已满（2/2）" in tail
        assert "pin_replace" in tail
        # 引导按主题查重 + 合并，避免同一个人/事/计划被反复记成多条
        assert "查重" in tail
        assert "合并" in tail
        assert "0 最旧" in tail

    @pytest.mark.asyncio
    async def test_sub_agent_skips_pool(self):
        cm = _manager()
        await cm.append_note("s1", "t1", 1, "关键结论X")
        dialect = DialectRegistry.get().get_dialect("native")

        tail = await cm._build_tail_message(
            _task("t1"), "", skip_session_level=True, dialect=dialect
        )

        assert "关键结论X" not in tail


class TestHistoryDoesNotRenderNote:
    """历史回灌不组装 NOTE（缓存稳定性）。"""

    def test_detail_loop_messages_omit_note(self):
        cm = _manager()
        dialect = DialectRegistry.get().get_dialect("native")
        loops = [
            {
                "loop_index": 1,
                "thinking_text": "思考内容",
                "summary": "关键结论X",
                "result": "",
                "executes": [
                    {"tool_name": "file_read", "tool_params": {"path": "a.py"}, "tool_result": "ok"}
                ],
            }
        ]

        messages = cm._build_detail_loop_messages(loops, dialect)

        assistant = next(m for m in messages if m.role == "assistant")
        # thinking 不再回灌历史区：reasoning_content 不作为 assistant content 回传
        assert "思考内容" not in assistant.content
        assert "关键结论X" not in assistant.content
        assert "NOTE" not in assistant.content


class TestBuildPlanCollectsNotes:
    """_build_plan 把前序任务的 NOTE 收进 task_facts（供索引/核对，不再作时间线素材）。"""

    def test_collects_notes_per_task(self):
        cm = _manager()
        task = _task("t_now")
        prev_turns = [
            {
                "task_id": "t1",
                "description": "任务t1",
                "result": "结果t1",
                "msg_line": 2,
                "loops": [
                    {"loop_index": 1, "thinking_text": "思考", "summary": "结论A", "result": ""},
                    {"loop_index": 2, "thinking_text": "思考", "summary": "", "result": ""},
                    {"loop_index": 3, "thinking_text": "思考", "summary": "结论B", "result": ""},
                ],
            }
        ]

        plan = cm._build_plan({}, prev_turns, task, total_tokens=1000)

        assert plan.task_facts["t1"]["notes"] == ["结论A", "结论B"]


class TestReloadPreservesSummary:
    """落盘→重载后 loop.summary 不丢（折叠时间线的数据前提）。"""

    @pytest.mark.asyncio
    async def test_get_task_with_loops_restores_summary(self):
        from crescent.storage.in_memory_stores import InMemoryAppendStore, InMemoryStateStore
        from crescent.storage.storage_manager import StorageManager

        storage = StorageManager(
            InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://test"
        )
        task = Task(
            workspace_id="ws1",
            task_id="t1",
            user_id="u1",
            session_id="s1",
            description="任务",
        )
        await storage.save_task(task)
        await storage.append_task_event(
            task,
            {"loop_index": 1, "summary": "关键结论X", "thinking": {}},
        )

        reloaded = await storage.get_task_with_loops("t1", "ws1")

        assert reloaded is not None
        assert reloaded.agent_loops[0].summary == "关键结论X"


class TestNotePoolStorage:
    """NOTE 池 / 记忆游标的会话级落盘（memory / file 两种后端）。"""

    @pytest.fixture(params=["memory", "file"])
    def storage(self, request, tmp_path):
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

    def _manager(self, storage: StorageManager) -> ContextManager:
        cm = ContextManager(storage_manager=storage, memory_store=MagicMock())
        cm._config = CompressionConfig(pinned_max_count=10)
        return cm

    def test_physical_paths_under_session_dir(self):
        """两处产物都落在 session 目录内：NOTE 池 pinned.json / 记忆游标 memory_cursor.json。"""
        assert StorageManager._session_pinned_path("s1") == "sessions/s1/pinned.json"
        assert (
            StorageManager._session_memory_cursor_path("s1")
            == "sessions/s1/memory_cursor.json"
        )

    @pytest.mark.asyncio
    async def test_pool_written_to_pinned_json(self, storage):
        cm = self._manager(storage)
        await cm.append_note("s1", "t1", 1, "结论A")

        assert await storage.read_session_pinned("s1") == [
            {"task_id": "t1", "loop_index": 1, "content": "结论A"}
        ]

    @pytest.mark.asyncio
    async def test_pool_survives_new_manager(self, storage):
        await self._manager(storage).append_note("s1", "t1", 1, "结论A")

        # 新实例（等价于进程重启）从盘上装回
        revived = self._manager(storage)
        pool = await revived._load_note_pool("s1")

        assert [e["content"] for e in pool] == ["结论A"]

    @pytest.mark.asyncio
    async def test_clear_note_pool_clears_disk(self, storage):
        cm = self._manager(storage)
        await cm.append_note("s1", "t1", 1, "结论A")

        await cm.clear_note_pool("s1")

        assert await storage.read_session_pinned("s1") == []
        assert await self._manager(storage)._load_note_pool("s1") == []

    @pytest.mark.asyncio
    async def test_clear_session_messages_clears_pool(self, storage):
        cm = self._manager(storage)
        await cm.append_note("s1", "t1", 1, "结论A")

        await storage.clear_session_messages("s1")

        assert await storage.read_session_pinned("s1") == []

    @pytest.mark.asyncio
    async def test_memory_cursor_lives_in_session_dir(self, storage):
        await storage.save_session_cursor("s1", {"last_scanned_msg_index": 4})

        assert await storage.load_session_cursor("s1") == {"last_scanned_msg_index": 4}

        await storage.clear_session_messages("s1")

        assert await storage.load_session_cursor("s1") == {}
