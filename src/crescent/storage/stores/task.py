"""TaskMixin — 任务 / 子任务 / 事件 / loop。

集中了任务路径解析与扫描逻辑（原 StorageManager 中重复 4 份的实现）。
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from crescent.models.task import (
    AgentLoop,
    CompressResult,
    ExecutionSummary,
    Task,
    TaskStatus,
)

logger = logging.getLogger(__name__)

_SUB_TASK_SEP = "__sub_"


class TaskMixin:
    """任务 CRUD、事件日志与路径解析。"""

    # ── 路径 ──────────────────────────────────────────────────

    @staticmethod
    def _split_subtask_id(task_id: str) -> tuple[str | None, str | None]:
        """拆分子任务 ID：返回 (parent_id, sub_id)；非子任务返回 (None, None)。"""
        if _SUB_TASK_SEP in task_id:
            parent_id, sub_id = task_id.split(_SUB_TASK_SEP, 1)
            return parent_id, sub_id
        return None, None

    @staticmethod
    def _resolve_task_loop_path(task: Task) -> str:
        """解析 task_loop.jsonl 的相对路径（同上规则）。"""
        ws_id = task.workspace_id
        if task.parent_id:
            _, sub_id = TaskMixin._split_subtask_id(task.task_id)
            sub_id = sub_id or task.task_id
            return f"workspaces/{ws_id}/tasks/{task.parent_id}/sub_tasks/{sub_id}/task_loop.jsonl"
        return f"workspaces/{ws_id}/tasks/{task.task_id}/task_loop.jsonl"

    @staticmethod
    def _task_loop_path_by_id(workspace_id: str, task_id: str) -> str:
        """按 (workspace_id, task_id) 直接解析 task_loop.jsonl 相对路径（含子任务）。"""
        parent_id, sub_id = TaskMixin._split_subtask_id(task_id)
        if parent_id:
            return (
                f"workspaces/{workspace_id}/tasks/{parent_id}"
                f"/sub_tasks/{sub_id}/task_loop.jsonl"
            )
        return f"workspaces/{workspace_id}/tasks/{task_id}/task_loop.jsonl"

    # ── 查询 ───────────────────────────────────────────────────

    async def get_task(self, task_id: str, workspace_id: str = "") -> Task | None:
        """读取任务状态，按已知 (workspace_id, task_id) 直查。

        注意：返回的 task.agent_loops 为空列表，只有 execution_summary。
        如需完整 agent_loops，请使用 get_task_with_loops。

        任务不存在返回 None。``workspace_id`` 缺省时按 ``task_id`` 全局直查
        （子任务 ID 自编码父任务，仍是索引命中而非扫描）；任务元数据由
        meta db 承载，不再需要调用方从消息 / 事件上下文携带 workspace_id，
        但保留该参数以兼容既有调用点。
        """
        data = await self._meta.get_task(task_id, workspace_id)
        if not data:
            return None
        return self._dict_to_task(data, workspace_id=workspace_id)

    async def get_task_with_loops(self, task_id: str, workspace_id: str) -> Task | None:
        """读取任务状态 + 完整的 agent_loops（从 task_loop.jsonl 加载）。

        用于需要完整执行历史的场景（如调试、前端展示详情）。
        workspace_id 必传（语义同 get_task）：已知归属工作区时直读，
        避免按 task_id 全工作区扫描。
        """
        task = await self.get_task(task_id, workspace_id)
        if not task:
            return None

        # 利用 task 对象本身的 parent_id 解析路径
        loop_path = self._resolve_task_loop_path(task)
        loops_data = self._dedupe_loop_events(await self._append.read_all(loop_path))
        loops: list[AgentLoop] = []
        for ld in loops_data:
            compress = None
            if ld.get("compress"):
                cd = ld["compress"]
                compress = CompressResult(
                    success=cd.get("success", False),
                    result=cd.get("result", ""),
                    loop_range=cd.get("loop_range", ""),
                )
            loops.append(
                AgentLoop(
                    loop_id=ld.get("loop_id", ""),
                    loop_index=ld.get("loop_index", 0),
                    thinking=ld.get("thinking", {}),
                    execute=ld.get("execute", {}),
                    # 还原本轮全部工具执行（单轮多调用）：`execute` 只是首条视图，
                    # 缺失 `executes` 会让重载后 loop_executes() 回退到单条，
                    # 前端回放只剩一次工具调用
                    executes=ld.get("executes") or [],
                    delegations=ld.get("delegations") or [],
                    waiting_children=bool(ld.get("waiting_children", False)),
                    compress=compress,
                    # 还原本轮 NOTE（进展/关键结论段）：折叠为执行概况的
                    # 「关键结论时间线」直接以原文取自该字段；缺失会让重载后
                    # 的循环回灌 / 折叠时间线丢掉全部结论
                    summary=ld.get("summary", "") or "",
                    token_usage=ld.get("token_usage", 0),
                    prompt_tokens=ld.get("prompt_tokens", 0),
                    completion_tokens=ld.get("completion_tokens", 0),
                    timestamp=ld.get("timestamp", ""),
                )
            )

        task.agent_loops = loops
        return task

    async def list_tasks(
        self, user_id: str, status: str | None = None, include_sub_tasks: bool = False
    ) -> list[Task]:
        """列出用户的任务（按 created_at 倒序）。

        Args:
            include_sub_tasks: False 时过滤掉子任务（默认，避免列表混入子任务）。
        """
        rows = await self._meta.list_tasks(
            user_id, status=status, include_sub_tasks=include_sub_tasks
        )
        return [self._dict_to_task(d) for d in rows]

    async def list_tasks_by_status(
        self, status: TaskStatus | str, include_sub_tasks: bool = False
    ) -> list[Task]:
        """按状态列出全部任务（跨用户/工作区，供 DelegationWatcher 恢复扫描）。"""
        status_val = status.value if isinstance(status, TaskStatus) else str(status)
        rows = await self._meta.list_tasks_by_status(
            status_val, include_sub_tasks=include_sub_tasks
        )
        return [self._dict_to_task(d) for d in rows]

    async def list_sub_tasks(self, parent_task_id: str, workspace_id: str) -> list[Task]:
        """列出指定父任务下的所有子任务。

        子任务与父任务同工作区，按 (workspace_id, parent_id) 索引查询。
        """
        rows = await self._meta.list_sub_tasks(parent_task_id, workspace_id)
        return [self._dict_to_task(d, workspace_id=workspace_id) for d in rows]

    # ── 写入 ───────────────────────────────────────────────────

    async def save_task(self, task: Task) -> None:
        """保存任务状态（整体替换）。"""
        logger.debug(
            "保存任务: task_id=%s, status=%s",
            task.task_id,
            task.status.value if hasattr(task.status, "value") else task.status,
        )
        data = self._task_to_dict(task)
        await self._meta.upsert_task(data)

    async def append_task_event(self, task: Task, event: dict) -> None:
        """追加任务事件到 task_loop.jsonl（O(1) 追加）。

        Args:
            task: Task 对象（parent_id 用于解析子任务嵌套路径，workspace_id
                定位文件——不做按 task_id 的全工作区扫描）。
        """
        path = self._resolve_task_loop_path(task)
        await self._append.append(path, event)

    async def read_task_events(self, task_id: str, workspace_id: str) -> list[dict]:
        """读取任务的原始事件列表（从 task_loop.jsonl）。

        用于 recall_task_detail 工具按需回溯指定轮次的执行详情。
        workspace_id 必传（语义同 get_task）；任务无记录返回 []。

        返回前按 loop_index 去重（保留每轮最后一条）：同轮补写的更新事件
        （如子 Agent 结果回填派发轮）会追加在文件末尾，不去重会让同一轮
        在详情里出现两次。
        """
        path = self._task_loop_path_by_id(workspace_id, task_id)
        return self._dedupe_loop_events(await self._append.read_all(path))

    @staticmethod
    def _dedupe_loop_events(rows: list[dict]) -> list[dict]:
        """按 loop_index 去重，保留每个轮次的**最后一条**事件。

        task_loop.jsonl 保持 append-only O(1)：某一轮需要补写内容时（如
        DelegationWatcher 把子 Agent 结果回填派发轮）追加一条同 loop_index
        的更新事件，读取时以最后一条为准。行的位置沿用首次出现处，保证
        agent_loops 的轮次顺序不变；缺失 loop_index 的旧行原样保留。
        """
        result: list[dict] = []
        positions: dict[Any, int] = {}
        for row in rows:
            idx = row.get("loop_index")
            if idx is None:
                result.append(row)
                continue
            pos = positions.get(idx)
            if pos is None:
                positions[idx] = len(result)
                result.append(row)
            else:
                result[pos] = row
        return result

    async def get_task_last_loop_tokens(self, task_id: str, workspace_id: str) -> dict:
        """读取任务最后一轮 loop 的 token 统计（O(1) 尾部读取）。

        返回 {"prompt_tokens": int, "completion_tokens": int, "token_usage": int}，
        任务不存在或无 loop 时返回全 0。workspace_id 必传（语义同 get_task）。
        """
        task = await self.get_task(task_id, workspace_id)
        if not task:
            return {"prompt_tokens": 0, "completion_tokens": 0, "token_usage": 0}
        loop_path = self._resolve_task_loop_path(task)
        last_rows = await self._append.read_last(loop_path, 1)
        if not last_rows:
            return {"prompt_tokens": 0, "completion_tokens": 0, "token_usage": 0}
        ld = last_rows[-1]
        return {
            "prompt_tokens": ld.get("prompt_tokens", 0),
            "completion_tokens": ld.get("completion_tokens", 0),
            "token_usage": ld.get("token_usage", 0),
        }

    # ── 序列化 ─────────────────────────────────────────────────

    @staticmethod
    def _task_to_dict(task: Task) -> dict:
        """将 Task 序列化为 JSON 兼容字典。

        关键优化：不保存完整的 agent_loops 到任务元数据，只保存执行摘要。
        完整的 agent_loops 已经保存在 task_loop.jsonl 中。
        """
        d = asdict(task)
        d["status"] = task.status.value if isinstance(task.status, TaskStatus) else task.status

        # 优化：移除 agent_loops，替换为 execution_summary
        original_loops = d.pop("agent_loops", [])
        if not d.get("execution_summary") and original_loops:
            # 自动生成执行摘要（不重复存储 result，完整结果已在 task.result 中）
            # 单轮多调用：executes 是权威列表，只看 execute（首条）会漏统计
            tools_used = list(
                {
                    ex.get("tool_name", "")
                    for loop in original_loops
                    for ex in (
                        loop.get("executes")
                        or ([loop["execute"]] if loop.get("execute") else [])
                    )
                }
            )
            tools_used = [t for t in tools_used if t]  # 过滤空字符串

            last_loop = original_loops[-1] if original_loops else None

            d["execution_summary"] = {
                "total_loops": len(original_loops),
                "tools_used": tools_used,
                "last_loop_index": last_loop["loop_index"] if last_loop else -1,
            }

        # 序列化 execution_summary 中的对象
        if d.get("execution_summary") and hasattr(d["execution_summary"], "__dataclass_fields__"):
            d["execution_summary"] = asdict(d["execution_summary"])

        return d

    @staticmethod
    def _dict_to_task(data: dict, workspace_id: str | None = None) -> Task:
        """从字典反序列化 Task。

        注意：任务元数据中不再包含 agent_loops，只有 execution_summary。
        agent_loops 需要从 task_loop.jsonl 中加载（如果需要）。

        workspace_id 以存储路径（data/workspaces/{ws_id}/tasks/...）推导值为准，
        文件内字段缺失时兜底（任务物理存放于哪个工作区即归属哪个工作区）。
        """
        # 优化：agent_loops 不进任务元数据，初始化为空列表
        loops: list[AgentLoop] = []

        status_val = data.get("status", "pending")
        try:
            status = TaskStatus(status_val)
        except ValueError:
            status = TaskStatus.PENDING

        # 处理 execution_summary
        exec_summary = None
        if data.get("execution_summary"):
            es_data = data["execution_summary"]
            if hasattr(es_data, "__dataclass_fields__"):
                exec_summary = es_data
            else:
                exec_summary = ExecutionSummary(
                    total_loops=es_data.get("total_loops", 0),
                    tools_used=es_data.get("tools_used", []),
                    last_loop_index=es_data.get("last_loop_index", -1),
                    final_thinking=es_data.get("final_thinking", ""),
                )

        return Task(
            task_id=data.get("task_id", ""),
            user_id=data.get("user_id", ""),
            session_id=data.get("session_id", ""),
            description=data.get("description", ""),
            status=status,
            agent_type=data.get("agent_type", "task"),
            sub_tasks=data.get("sub_tasks", []),
            agent_loops=loops,  # 运行时为空，需要从 task_loop.jsonl 加载
            parent_id=data.get("parent_id"),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
            completed_at=data.get("completed_at"),
            result=data.get("result"),
            error=data.get("error"),
            total_tokens=data.get("total_tokens", 0),
            metadata=data.get("metadata", {}),
            workspace_id=data.get("workspace_id") or workspace_id or "",
            execution_summary=exec_summary,
        )
