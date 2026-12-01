"""存储优化方案A 的回归测试：任务元数据只存摘要，完整 agent_loops 落文件。

原文件是扫真实 ``data/`` 目录的打印式诊断脚本（``glob("*/tasks/*/task.json")``）。
任务元数据迁到 SQLite 后 ``task.json`` 已不存在，脚本退化为永远走「没找到任务文件」
分支的空转。此处改写为自包含断言：

1. ``save_task`` 不把 ``agent_loops`` 写进元数据，只写 ``execution_summary``；
2. 循环事件追加到 ``task_loop.jsonl``，``get_task_with_loops`` 能原样读回；
3. 追加循环事件只让文件变大，元数据行不随之膨胀（方案A 的核心收益）。
"""

from __future__ import annotations

import json

import pytest

from crescent.models.task import AgentLoop, Task, TaskStatus, loop_executes
from crescent.storage.in_memory_stores import InMemoryAppendStore, InMemoryStateStore
from crescent.storage.storage_manager import StorageManager


@pytest.fixture()
def storage_manager() -> StorageManager:
    return StorageManager(InMemoryStateStore(), InMemoryAppendStore(), base_dir="mem://test")


def _loop_event(index: int, tool_name: str) -> dict:
    return {
        "loop_id": f"loop_{index}",
        "loop_index": index,
        "thinking": {"thinking": f"think-{index}", "result": f"result-{index}"},
        "executes": [
            {"tool_name": tool_name, "tool_params": {}, "tool_result": "ok", "success": True}
        ],
        "token_usage": 10 * index,
    }


async def test_agent_loops_not_persisted_to_metadata(storage_manager: StorageManager) -> None:
    """agent_loops 不落元数据，execution_summary 落元数据。"""
    task = Task(
        task_id="t1",
        workspace_id="ws1",
        user_id="user1",
        status=TaskStatus.RUNNING,
        agent_loops=[
            AgentLoop(
                loop_id="loop_0",
                loop_index=0,
                thinking={"thinking": "t", "result": "r"},
                executes=[
                    {
                        "tool_name": "read_file",
                        "tool_params": {},
                        "tool_result": "",
                        "success": True,
                    }
                ],
            )
        ],
    )
    await storage_manager.save_task(task)

    row = await storage_manager._meta.get_task("t1", "ws1")
    assert row is not None
    assert "agent_loops" not in row, "完整 loops 不应出现在元数据里"
    # 自动生成的摘要只有三个键（不重复存 result，完整结果在 task.result 里）
    assert row["execution_summary"] == {
        "total_loops": 1,
        "tools_used": ["read_file"],
        "last_loop_index": 0,
    }

    reloaded = await storage_manager.get_task("t1", "ws1")
    assert reloaded.agent_loops == []
    assert reloaded.execution_summary.total_loops == 1
    assert reloaded.execution_summary.tools_used == ["read_file"]


async def test_loop_events_round_trip_through_jsonl(storage_manager: StorageManager) -> None:
    """循环事件落 task_loop.jsonl，并可原样读回。"""
    task = Task(task_id="t1", workspace_id="ws1", user_id="user1", status=TaskStatus.RUNNING)
    await storage_manager.save_task(task)

    for i, tool in enumerate(("read_file", "write_file")):
        await storage_manager.append_task_event(task, _loop_event(i, tool))

    path = "workspaces/ws1/tasks/t1/task_loop.jsonl"
    assert len(await storage_manager._append.read_all(path)) == 2

    full = await storage_manager.get_task_with_loops("t1", "ws1")
    assert [loop.loop_id for loop in full.agent_loops] == ["loop_0", "loop_1"]
    # 事件里权威的工具字段是 executes（execute 只是单调用时的首条视图）
    assert [loop_executes(loop)[0]["tool_name"] for loop in full.agent_loops] == [
        "read_file",
        "write_file",
    ]
    assert full.agent_loops[1].token_usage == 10


async def test_metadata_row_does_not_grow_with_loops(storage_manager: StorageManager) -> None:
    """追加循环事件只让文件变大，元数据行体积不变。"""
    task = Task(task_id="t1", workspace_id="ws1", user_id="user1", status=TaskStatus.RUNNING)
    await storage_manager.save_task(task)
    size_before = len(
        json.dumps(await storage_manager._meta.get_task("t1", "ws1"), ensure_ascii=False)
    )

    for i in range(20):
        await storage_manager.append_task_event(task, _loop_event(i, "read_file"))

    size_after = len(
        json.dumps(await storage_manager._meta.get_task("t1", "ws1"), ensure_ascii=False)
    )
    assert size_after == size_before

    loop_rows = await storage_manager._append.read_all("workspaces/ws1/tasks/t1/task_loop.jsonl")
    assert len(loop_rows) == 20
