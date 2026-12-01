"""SubTaskExecutorMixin — 子任务派发 / 批量执行 / 反馈格式化 / delegation 提交。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

from crescent.core.event_bus import EventType
from crescent.models.task import AgentLoop, Task, TaskStatus

logger = logging.getLogger(__name__)


class SubTaskExecutorMixin:
    """spawn_sub_tasks 执行原语与子任务运行。"""

    @staticmethod
    def _get_task_depth(task: Task) -> int:
        """根据 task_id 计算当前任务深度（根任务=0，子任务=1，孙任务=2...）。"""
        return task.task_id.count("__sub_")

    # ── 原生方言 delegation（异步提交，设计大纲 §4.3.1 / §4.4 / §4.5）──

    async def _handle_delegations(
        self,
        parent_task: Task,
        loop_index: int,
        delegations: list[dict],
        agent_loop: AgentLoop,
        ctx=None,
    ) -> None:
        """处理 native 方言的 delegation 声明（content 内流式标签解析产物）。

        delegation 是当前 agent_loop 的**终止性结论**：仅做「提交并说明」——
        校验 → 创建/排队子 Agent（独立 Task，经 TaskQueue 调度）→ 记录
        delegation 状态 → 父任务进入 waiting_children 并持久化。不等待子 Agent，
        子 Agent 全部终态后由 DelegationWatcher 唤醒父任务执行新的汇总 loop。

        与普通 tool_calls 互斥：调用方在互斥校验通过后才进入本方法。
        """
        from crescent.utils.id_generator import generate_id

        if self._task_queue is None:
            logger.error(
                "Task %s: 未注入 task_queue，delegation 无法提交", parent_task.task_id
            )
            agent_loop.delegations = [{
                "status": "failed",
                "error": "task_queue 未注入",
            }]
            return

        depth = self._get_task_depth(parent_task)
        parent_snapshot = self._build_parent_snapshot(parent_task)
        errors: list[str] = []
        all_child_ids: list[str] = []
        all_agents: list[dict] = []
        submitted: list[dict] = []
        # 幂等登记：同 loop_index 已有未完成 delegation 时不重复创建
        if self._has_pending_delegation(parent_task, loop_index):
            errors.append("重复 delegation 提交（幂等拦截）")

        delegation_id = generate_id()
        max_parallel = 3

        if not errors:
            for decl in delegations:
                batch = await self._submit_delegation_decl(
                    parent_task=parent_task,
                    decl=decl,
                    depth=depth,
                    parent_snapshot=parent_snapshot,
                    delegation_id=delegation_id,
                    loop_index=loop_index,
                    errors=errors,
                    submitted=submitted,
                )
                if batch is None:
                    continue
                child_ids, batch_agents, max_parallel = batch
                if child_ids:
                    all_child_ids.extend(child_ids)
                    all_agents.extend(batch_agents)
                    # 发布批量开始事件（复用子任务事件族，携带 delegation_id）
                    await self._event_bus.publish(
                        EventType.SUB_AGENTS_BATCH_START,
                        {
                            "agents": batch_agents,
                            "parent_task_id": parent_task.task_id,
                            "session_id": parent_task.session_id,
                            "loop_index": loop_index,
                            "max_parallel": max_parallel,
                            "delegation_id": delegation_id,
                        },
                    )

        if not all_child_ids:
            logger.error(
                "Task %s: delegation 提交失败，未创建任何子任务: %s",
                parent_task.task_id,
                "; ".join(errors) or "无有效 delegation",
            )
            error_text = "; ".join(errors) or "无有效子任务"
            agent_loop.delegations = [{
                "status": "failed",
                "error": error_text,
                "agents": all_agents,
            }]
            return

        await self._record_delegation_submission(
            parent_task=parent_task,
            agent_loop=agent_loop,
            delegation_id=delegation_id,
            loop_index=loop_index,
            all_child_ids=all_child_ids,
            all_agents=all_agents,
            submitted=submitted,
            max_parallel=max_parallel,
            errors=errors,
        )

    async def _record_delegation_submission(
        self,
        *,
        parent_task: Task,
        agent_loop: AgentLoop,
        delegation_id: str,
        loop_index: int,
        all_child_ids: list[str],
        all_agents: list[dict[str, Any]],
        submitted: list[dict[str, Any]],
        max_parallel: int,
        errors: list[str],
    ) -> None:
        """登记已提交的 delegation：父任务 metadata / 本轮结论 / 唤醒登记 / 落盘。"""
        # ── 记录 delegation 状态（独立于 executes，持久化到父任务 metadata）──
        now = datetime.now().isoformat()
        delegations_meta = parent_task.metadata.setdefault("delegations", [])
        delegations_meta.append(
            {
                "delegation_id": delegation_id,
                "parent_task_id": parent_task.task_id,
                "child_task_ids": all_child_ids,
                "status": "running",  # queued/running
                "type": "sub_agent",
                "label": "",
                "agents": submitted,
                "loop_index": loop_index,
                "created_at": now,
                "completed_at": None,
                "error": "; ".join(errors) if errors else "",
            }
        )

        agent_loop.delegations = [{
            "delegation_id": delegation_id,
            "type": "sub_agent",
            "status": "submitted",
            "child_task_ids": all_child_ids,
            "agents": all_agents,
            "max_parallel": max_parallel,
            "error": "; ".join(errors) if errors else "",
        }]
        agent_loop.waiting_children = True

        # DelegationWatcher 登记（子任务终态 → 唤醒父任务）
        if self._delegation_watcher is not None:
            self._delegation_watcher.track(
                delegation_id, parent_task.task_id, all_child_ids, parent_task.workspace_id
            )

        # 父任务进入 waiting_children 并持久化（TaskRegistry 保留登记）
        parent_task.status = TaskStatus.WAITING_CHILDREN
        await self._storage.save_task(parent_task)

        logger.info(
            "Task %s: delegation 已提交 delegation_id=%s, children=%d",
            parent_task.task_id,
            delegation_id,
            len(all_child_ids),
        )

    @staticmethod
    def _has_pending_delegation(parent_task: Task, loop_index: int) -> bool:
        """幂等登记：同 loop_index 已有未完成 delegation 时返回 True（不重复创建）。"""
        existing = [
            d
            for d in (parent_task.metadata.get("delegations") or [])
            if d.get("loop_index") == loop_index
            and d.get("status") in ("queued", "running")
        ]
        if not existing:
            return False
        # 幂等保护：该轮已有未完成的 delegation，属设计内的正常路径（非异常）
        logger.debug(
            "Task %s Loop %d: 该轮已有未完成的 delegation(%s)，跳过重复提交（幂等）",
            parent_task.task_id,
            loop_index,
            existing[0].get("delegation_id", ""),
        )
        return True

    async def _submit_delegation_decl(
        self,
        *,
        parent_task: Task,
        decl: dict[str, Any],
        depth: int,
        parent_snapshot: str,
        delegation_id: str,
        loop_index: int,
        errors: list[str],
        submitted: list[dict[str, Any]],
    ) -> tuple[list[str], list[dict[str, Any]], int] | None:
        """校验并提交一条 delegation 声明。

        Returns:
            (子任务 ID 列表, 批次 agent 列表, max_parallel)；声明未通过校验时
            返回 None，原因已追加进 errors。
        """
        from crescent.execution.task_agent import (
            _MAX_SUB_TASK_DEPTH,
            _MAX_SUB_TASKS_PER_BATCH,
        )
        from crescent.execution.task_queue import QueueEntry

        d_type = decl.get("type", "sub_agent")
        payload = decl.get("payload", {})
        if not isinstance(payload, dict):
            errors.append("delegation payload 非法")
            return None
        if d_type != "sub_agent":
            errors.append(f"未知 delegation type: {d_type}")
            logger.warning("delegation 未知 type 已拒绝: %s", d_type)
            return None
        agents = payload.get("agents") or []
        if not agents:
            errors.append("delegation agents 列表为空")
            return None
        if depth >= _MAX_SUB_TASK_DEPTH:
            errors.append("子任务不能再派生子任务（深度限制）")
            return None
        if len(agents) > _MAX_SUB_TASKS_PER_BATCH:
            errors.append(f"delegation 子任务数量超过上限({_MAX_SUB_TASKS_PER_BATCH})")
            return None
        max_parallel = min(int(payload.get("max_parallel", 3) or 3), 5)

        child_ids: list[str] = []
        batch_agents: list[dict[str, Any]] = []
        for j, agent_def in enumerate(agents):
            if not isinstance(agent_def, dict):
                continue
            sub_id = str(agent_def.get("id", f"agent_{j}"))
            goal = str(agent_def.get("goal", "")).strip()
            if not goal:
                errors.append(f"delegation 子任务 {sub_id} 缺少 goal")
                continue
            sub_task_id = f"{parent_task.task_id}__sub_{loop_index}_{sub_id}"
            child_ids.append(sub_task_id)
            batch_agents.append({"id": sub_id, "goal": goal})

            sub_task = self._build_delegation_sub_task(
                parent_task=parent_task,
                sub_task_id=sub_task_id,
                sub_id=sub_id,
                goal=goal,
                depth=depth,
                parent_snapshot=parent_snapshot,
                delegation_id=delegation_id,
                loop_index=loop_index,
                agent_def=agent_def,
            )
            entry = QueueEntry(
                task_id=sub_task_id,
                user_id=parent_task.user_id,
                session_id=parent_task.session_id,
                description=goal,
                priority=1,
                task=sub_task,
                # 组级调度域（docs/设计文档/执行层.md + §10.2）：同批次子 Agent 共用
                # 一个组，跳过父任务的会话门闩，改受声明的 max_parallel 约束。
                # session_id 仍继承父任务——不伪造 session_id，避免污染任务持久化、
                # WebSocket 归属、权限快照与会话查询（事件路由依赖它）。
                concurrency_group=f"delegation:{delegation_id}",
                max_concurrent_in_group=max_parallel,
            )
            try:
                submit_result = await self._task_queue.submit(entry)
                submitted.append(
                    {
                        "sub_task_id": sub_task_id,
                        "sub_id": sub_id,
                        "goal": goal,
                        "status": submit_result.get("status", "queued"),
                    }
                )
            except Exception as e:  # noqa: BLE001
                errors.append(f"子任务 {sub_id} 提交失败: {e}")
                child_ids.remove(sub_task_id)

        return child_ids, batch_agents, max_parallel

    @staticmethod
    def _build_delegation_sub_task(
        *,
        parent_task: Task,
        sub_task_id: str,
        sub_id: str,
        goal: str,
        depth: int,
        parent_snapshot: str,
        delegation_id: str,
        loop_index: int,
        agent_def: dict[str, Any],
    ) -> Task:
        """构建 delegation 子 Agent 任务（元数据快照父任务的渠道/权限/工作区）。"""
        return Task(
            task_id=sub_task_id,
            user_id=parent_task.user_id,
            session_id=parent_task.session_id,
            description=goal,
            agent_type="sub_agent",
            workspace_id=parent_task.workspace_id,
            parent_id=parent_task.task_id,
            metadata={
                "is_sub_agent": True,
                "depth": depth + 1,
                "parent_snapshot": parent_snapshot,
                "parent_task_id": parent_task.task_id,
                "sub_id": sub_id,
                # 继承父任务来源渠道/权限/工作区（任务级快照）
                "source": parent_task.metadata.get("source", ""),
                "permission_level": parent_task.metadata.get("permission_level", "local"),
                "workspace_id": parent_task.metadata.get("workspace_id", "")
                or parent_task.workspace_id,
                # 子任务自身轮数上限（复用 max_loops 机制，必然终态）
                "max_loops": min(int(agent_def.get("max_loops", 15)), 15),
                # delegation 标识（事件 / 唤醒链路用）
                "delegation_id": delegation_id,
                "parent_loop_index": loop_index,
                "delegation_label": agent_def.get("label", ""),
            },
        )

    async def _handle_spawn_sub_tasks(
        self,
        parent_task: Task,
        params: dict,
        agent_loop: AgentLoop,
        loop_index: int = 0,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        """处理 spawn_sub_tasks 执行原语。

        创建子 Task 并发执行，每个子任务复用 _execute_loop 机制。
        结果格式化后写入 agent_loop.execute。cancel_event 透传给子任务，
        父任务取消时子任务同步取消（docs/审查与方案/未实现项重构方案.md H）。
        """
        from crescent.execution.task_agent import (
            _MAX_SUB_TASK_DEPTH,
            _MAX_SUB_TASKS_PER_BATCH,
        )

        depth = self._get_task_depth(parent_task)
        if depth >= _MAX_SUB_TASK_DEPTH:
            self._set_spawn_failure(
                agent_loop, "[执行失败] 子任务不能再派生子任务（深度限制）", "深度限制"
            )
            return

        agents = params.get("agents", [])
        if not agents:
            self._set_spawn_failure(agent_loop, "[执行失败] agents 列表不能为空", "agents 为空")
            return

        # 截断超限的列表
        if len(agents) > _MAX_SUB_TASKS_PER_BATCH:
            agents = agents[:_MAX_SUB_TASKS_PER_BATCH]

        max_parallel = min(int(params.get("max_parallel", 3)), 5)
        timeout_seconds = min(int(params.get("timeout_seconds", 180)), 300)

        # 构建父任务快照（注入到子任务上下文）
        parent_snapshot = self._build_parent_snapshot(parent_task)

        # 发布批量开始事件
        await self._publish_spawn_batch_start(parent_task, agents, loop_index, max_parallel)

        # 并发执行
        semaphore = asyncio.Semaphore(max_parallel)

        async def _run_with_sem(agent_def: dict, index: int):
            async with semaphore:
                return await self._run_sub_task(
                    parent_task=parent_task,
                    goal=str(agent_def.get("goal", "")),
                    sub_id=str(agent_def.get("id", f"agent_{index}")),
                    parent_snapshot=parent_snapshot,
                    timeout_seconds=timeout_seconds,
                    max_loops=min(int(agent_def.get("max_loops", 15)), 15),
                    loop_index=loop_index,
                    cancel_event=cancel_event,
                )

        _t0 = time.monotonic()
        # 批量超时收割（docs/审查与方案/未实现项重构方案.md H）：用 asyncio.wait 代替 wait_for(gather)，
        # 超时后保留已完成子任务的真实结果，仅未完成者标记"批量超时"。
        tasks = [asyncio.create_task(_run_with_sem(a, i)) for i, a in enumerate(agents)]
        done, pending = await asyncio.wait(
            tasks,
            timeout=timeout_seconds,
            return_when=asyncio.ALL_COMPLETED,
        )
        # asyncio.wait 返回 set，直接遍历会按哈希顺序产生结果；执行仍然并发，
        # 但对外的批次结果必须按 agents 声明顺序，保证前端详情稳定且可比对。
        results: list[dict] = [tasks[i].result() for i in range(len(tasks)) if tasks[i] in done]
        if pending:
            timed_out = await self._harvest_pending_sub_tasks(
                tasks, pending, agents, timeout_seconds
            )
            results.extend(timed_out)
        result_by_sub_id = {str(result.get("sub_id")): result for result in results}
        results = [
            result_by_sub_id[str(agent.get("id", f"agent_{i}"))]
            for i, agent in enumerate(agents)
            if str(agent.get("id", f"agent_{i}")) in result_by_sub_id
        ]
        elapsed_ms = (time.monotonic() - _t0) * 1000

        # 发布批量完成事件
        await self._publish_spawn_batch_end(parent_task, results, loop_index)

        await self._finalize_spawn_batch(
            parent_task=parent_task,
            agent_loop=agent_loop,
            params=params,
            results=results,
            loop_index=loop_index,
            elapsed_ms=elapsed_ms,
        )

    async def _finalize_spawn_batch(
        self,
        *,
        parent_task: Task,
        agent_loop: AgentLoop,
        params: dict[str, Any],
        results: list[dict[str, Any]],
        loop_index: int,
        elapsed_ms: float,
    ) -> None:
        """格式化批量结果写入 agent_loop，并把子任务登记到父任务。"""
        from crescent.execution.task_agent import SPAWN_SUB_TASKS

        feedback = self._format_batch_sub_task_feedback(results)
        success_count = sum(1 for r in results if r.get("success"))
        agent_loop.execute = {
            "tool_name": SPAWN_SUB_TASKS,
            "tool_params": params,
            "tool_result": feedback,
            "success": success_count > 0,
            "error": ""
            if success_count == len(results)
            else f"{len(results) - success_count} 个子任务失败",
        }
        # 将子任务 ID 记录到父任务的 sub_tasks 并保存
        for r in results:
            parent_task.sub_tasks.append(
                {
                    "sub_task_id": f"{parent_task.task_id}__sub_{loop_index}_{r['sub_id']}",
                    "sub_id": r["sub_id"],
                    "loop_index": loop_index,
                    "goal": r["goal"],
                    "success": r["success"],
                }
            )
        await self._storage.save_task(parent_task)

        logger.info(
            "[SubTask] 批量完成: %d/%d 成功, 耗时=%.1fs",
            success_count,
            len(results),
            elapsed_ms / 1000,
        )

    @staticmethod
    def _set_spawn_failure(agent_loop: AgentLoop, tool_result: str, error: str) -> None:
        """spawn 前置校验失败：以失败结论写入本轮 execute。"""
        from crescent.execution.task_agent import SPAWN_SUB_TASKS

        agent_loop.execute = {
            "tool_name": SPAWN_SUB_TASKS,
            "tool_result": tool_result,
            "success": False,
            "error": error,
        }

    async def _publish_spawn_batch_start(
        self,
        parent_task: Task,
        agents: list[dict[str, Any]],
        loop_index: int,
        max_parallel: int,
    ) -> None:
        """发布批量子 Agent 启动事件。"""
        await self._event_bus.publish(
            EventType.SUB_AGENTS_BATCH_START,
            {
                "agents": [
                    {"id": a.get("id", str(i)), "goal": a.get("goal", "")}
                    for i, a in enumerate(agents)
                ],
                "parent_task_id": parent_task.task_id,
                "session_id": parent_task.session_id,
                # 多轮 spawn 时前端依此定位对应批次的容器（与 sub_task_id 中的 loop_index 一致）
                "loop_index": loop_index,
                "max_parallel": max_parallel,
            },
        )

    async def _publish_spawn_batch_end(
        self, parent_task: Task, results: list[dict[str, Any]], loop_index: int
    ) -> None:
        """发布批量子 Agent 完成事件。"""
        await self._event_bus.publish(
            EventType.SUB_AGENTS_BATCH_END,
            {
                "results": results,
                "parent_task_id": parent_task.task_id,
                "session_id": parent_task.session_id,
                "loop_index": loop_index,
            },
        )

    async def _harvest_pending_sub_tasks(
        self,
        tasks: list[asyncio.Task[Any]],
        pending: set[asyncio.Task[Any]],
        agents: list[dict[str, Any]],
        timeout_seconds: int,
    ) -> list[dict[str, Any]]:
        """批量超时收割：取消未完成子任务并生成其「批量超时」结果条目。

        用 asyncio.wait 代替 wait_for(gather)（docs/审查与方案/未实现项重构方案.md H）：超时可保留已完成
        子任务的真实结果，仅未完成者标记超时。
        """
        logger.warning("spawn_sub_tasks: %d 个子任务超时 (%ds)", len(pending), timeout_seconds)
        timed_out: list[dict[str, Any]] = []
        for i, a in enumerate(agents):
            if tasks[i] in pending:
                tasks[i].cancel()
                timed_out.append(
                    {
                        "sub_id": str(a.get("id", f"agent_{i}")),
                        "goal": str(a.get("goal", "")),
                        "success": False,
                        "error": f"批量超时 ({timeout_seconds}s)",
                        "summary": "",
                        "loops": 0,
                        "tokens": 0,
                        "elapsed_ms": timeout_seconds * 1000,
                    }
                )
        await asyncio.gather(*pending, return_exceptions=True)
        return timed_out

    async def _run_sub_task(
        self,
        parent_task: Task,
        goal: str,
        sub_id: str,
        parent_snapshot: str,
        timeout_seconds: int = 180,
        max_loops: int = 15,
        loop_index: int = 0,
        cancel_event: asyncio.Event | None = None,
    ) -> dict:
        """运行单个子任务（流式执行）。

        cancel_event 透传父任务取消信号：父任务取消时子任务同步终止（docs/审查与方案/未实现项重构方案.md H）。

        Returns:
            dict: {sub_id, goal, success, error, summary, loops, tokens, elapsed_ms}
        """
        t0 = time.monotonic()
        # 子任务 ID 包含父任务的 loop_index，避免多轮循环中同名 sub_id 冲突
        sub_task_id = f"{parent_task.task_id}__sub_{loop_index}_{sub_id}"

        sub_task = self._build_streamed_sub_task(
            parent_task=parent_task,
            sub_task_id=sub_task_id,
            sub_id=sub_id,
            goal=goal,
            parent_snapshot=parent_snapshot,
            max_loops=max_loops,
        )

        # 发布子任务启动事件
        await self._event_bus.publish(
            EventType.SUB_AGENT_START,
            {
                "sub_id": sub_id,
                "goal": goal,
                "depth": sub_task.metadata["depth"],
                "parent_task_id": parent_task.task_id,
                "session_id": parent_task.session_id,
                "loop_index": loop_index,
            },
        )

        logger.info(
            "SubTask 开始: sub_id=%s, goal=%.80s, depth=%d, max_loops=%d",
            sub_id,
            goal,
            sub_task.metadata["depth"],
            max_loops,
        )

        success, error, result_summary, loop_count, total_tokens = (
            await self._consume_sub_task_stream(
                sub_task=sub_task,
                parent_task=parent_task,
                sub_id=sub_id,
                loop_index=loop_index,
                cancel_event=cancel_event,
            )
        )

        elapsed_ms = (time.monotonic() - t0) * 1000

        await self._publish_sub_agent_end(
            parent_task=parent_task,
            sub_id=sub_id,
            goal=goal,
            success=success,
            result_summary=result_summary,
            loop_count=loop_count,
            total_tokens=total_tokens,
            elapsed_ms=elapsed_ms,
            error=error,
            loop_index=loop_index,
        )

        logger.info(
            "SubTask 完成: sub_id=%s, success=%s, loops=%d, tokens=%d, elapsed=%.1fs",
            sub_id,
            success,
            loop_count,
            total_tokens,
            elapsed_ms / 1000,
        )

        return {
            "sub_id": sub_id,
            "goal": goal,
            "success": success,
            "error": error,
            "summary": result_summary,
            "loops": loop_count,
            "tokens": total_tokens,
            "elapsed_ms": elapsed_ms,
        }

    async def _consume_sub_task_stream(
        self,
        *,
        sub_task: Task,
        parent_task: Task,
        sub_id: str,
        loop_index: int,
        cancel_event: asyncio.Event | None,
    ) -> tuple[bool, str, str, int, int]:
        """消费子任务流式事件，返回 (success, error, result_summary, loop_count, tokens)。

        done / cancelled / error 决定终态；_loop_result 累计轮次与 token 并发布进度
        事件；白名单内的事件转发给前端做实时渲染。
        """
        result_summary = "任务完成"
        total_tokens = 0
        # 注意：局部计数器命名 loop_count，避免遮蔽参数 loop_index（父任务的轮次，
        # 事件中的 loop_index 用于前端多轮 spawn 时定位对应批次容器）
        loop_count = 0
        success = True
        error = ""

        # 转发到前端的流式事件类型（其余如 done/_loop_result/paused 不外发）：
        # 让 chat 页面对子 Agent 条目做与父 Agent 一致的实时展示。
        # 注意：不落 stream_drafts，仅实时推送；断线期间错过的事件在子任务
        # 完成后通过详情懒加载（task storage）补齐。
        stream_forward_types = {
            "segment_open",
            "segment_close",
            "token",
            "tool_start",
            "tool_end",
        }

        try:
            async for evt in self.execute_stream(sub_task, cancel_event=cancel_event):
                evt_type = evt.get("type")
                if evt_type in stream_forward_types:
                    await self._forward_sub_agent_stream(parent_task, sub_id, loop_index, evt)
                if evt_type == "done":
                    result_summary = evt.get("content", "") or "任务完成"
                    break
                elif evt_type == "cancelled":
                    success = False
                    error = "子任务被取消"
                    break
                elif evt_type == "error":
                    success = False
                    error = evt.get("message", "子任务执行失败")
                    break
                elif evt_type == "_loop_result":
                    loop = evt.get("_loop")
                    if loop:
                        loop_count += 1
                        total_tokens += loop.token_usage
                        # 发布进度事件
                        await self._publish_sub_agent_progress(
                            parent_task, sub_id, loop_index, loop_count, loop
                        )

        except asyncio.CancelledError:
            # 不吞取消语义：记录后 re-raise，让父任务批量取消正确传播（docs/审查与方案/未实现项重构方案.md H）
            logger.info("SubTask 被取消: sub_id=%s", sub_id)
            success = False
            error = "子任务被取消"
            raise
        except Exception as e:
            logger.error("SubTask 执行异常: sub_id=%s, error=%s", sub_id, e)
            success = False
            error = f"子任务执行异常: {e}"

        return success, error, result_summary, loop_count, total_tokens

    @staticmethod
    def _build_streamed_sub_task(
        *,
        parent_task: Task,
        sub_task_id: str,
        sub_id: str,
        goal: str,
        parent_snapshot: str,
        max_loops: int,
    ) -> Task:
        """构建 spawn 子任务（任务级快照父任务的渠道/权限/工作区）。"""
        return Task(
            task_id=sub_task_id,
            user_id=parent_task.user_id,
            session_id=parent_task.session_id,
            description=goal,
            agent_type="sub_agent",
            workspace_id=parent_task.workspace_id,
            parent_id=parent_task.task_id,
            metadata={
                "is_sub_agent": True,
                "depth": SubTaskExecutorMixin._get_task_depth(parent_task) + 1,
                "parent_snapshot": parent_snapshot,
                "parent_task_id": parent_task.task_id,
                "sub_id": sub_id,
                # 继承父任务来源渠道（渠道敏感工具门控，如 customer_input 仅 Web）
                "source": parent_task.metadata.get("source", ""),
                # 继承电脑能力权限级别与工作区（任务级快照，运行中不切换）
                "permission_level": parent_task.metadata.get("permission_level", "local"),
                "workspace_id": parent_task.metadata.get("workspace_id", "")
                or parent_task.workspace_id,
                # P2-9: max_loops 写入 metadata，LoopGuard 读取生效（配合 P1-4 上限配置化）
                "max_loops": max_loops,
            },
        )

    async def _forward_sub_agent_stream(
        self, parent_task: Task, sub_id: str, loop_index: int, evt: dict[str, Any]
    ) -> None:
        """转发子 Agent 流式事件（token 级，前端实时渲染）。"""
        await self._event_bus.publish(
            EventType.SUB_AGENT_STREAM,
            {
                "sub_id": sub_id,
                "parent_task_id": parent_task.task_id,
                "session_id": parent_task.session_id,
                "loop_index": loop_index,
                "event": evt,
            },
        )

    async def _publish_sub_agent_progress(
        self,
        parent_task: Task,
        sub_id: str,
        loop_index: int,
        iteration: int,
        loop: AgentLoop,
    ) -> None:
        """发布子 Agent 单轮进度事件。"""
        await self._event_bus.publish(
            EventType.SUB_AGENT_PROGRESS,
            {
                "sub_id": sub_id,
                # loop_index 为父任务轮次（批次定位）；iteration 为子任务自身迭代数
                "loop_index": loop_index,
                "iteration": iteration,
                "tool_name": loop.execute.get("tool_name", "") if loop.execute else "",
                "thinking": (
                    loop.thinking.get("thinking", "") if isinstance(loop.thinking, dict) else ""
                )[:200],
                "parent_task_id": parent_task.task_id,
                "session_id": parent_task.session_id,
            },
        )

    async def _publish_sub_agent_end(
        self,
        *,
        parent_task: Task,
        sub_id: str,
        goal: str,
        success: bool,
        result_summary: str,
        loop_count: int,
        total_tokens: int,
        elapsed_ms: float,
        error: str,
        loop_index: int,
    ) -> None:
        """发布子 Agent 终态事件。

        注意：本事件不带 ``delegation_id``（spawn 路径的子任务也不写该字段），
        DelegationWatcher 会忽略它，因此 :meth:`summary` 的长度上限仅影响前端
        卡片的悬浮全文，不影响任何父任务的输入——spawn 路径的父任务反馈走
        ``_format_batch_sub_task_feedback``（内存 results，另有独立长度上限）。
        """
        await self._event_bus.publish(
            EventType.SUB_AGENT_END,
            {
                "sub_id": sub_id,
                "goal": goal,
                "success": success,
                "summary": result_summary[:500],
                "loops_count": loop_count,
                "token_usage": total_tokens,
                "elapsed_ms": elapsed_ms,
                "error": error,
                "parent_task_id": parent_task.task_id,
                # 子任务与父任务同工作区，供 DelegationWatcher 惰性登记直读父任务
                "workspace_id": parent_task.workspace_id,
                "session_id": parent_task.session_id,
                "loop_index": loop_index,
            },
        )

    @staticmethod
    def _build_parent_snapshot(parent_task: Task) -> str:
        """构建父任务上下文摘要（注入到子任务上下文）。"""
        from crescent.capability.context.token_utils import truncate_text

        parts = [f"## 父任务整体目标（仅供参考，不是你的任务范围）\n{parent_task.description}"]

        if parent_task.agent_loops:
            parts.append("\n## 父任务执行进展")
            for loop in parent_task.agent_loops[-3:]:
                tool_name = loop.execute.get("tool_name", "") if loop.execute else ""
                tool_result = loop.execute.get("tool_result", "") if loop.execute else ""
                if tool_name:
                    parts.append(
                        f"- Loop {loop.loop_index}: 调用 {tool_name} → {truncate_text(tool_result, 300)}"  # noqa: E501
                    )

        return "\n".join(parts)

    @staticmethod
    def _format_batch_sub_task_feedback(results: list[dict]) -> str:
        """格式化批量子任务结果为 LLM 可读的反馈文本。"""
        from crescent.capability.context.token_utils import truncate_text

        success_count = sum(1 for r in results if r.get("success"))
        total = len(results)
        status = "[执行成功]" if success_count == total else f"[部分成功 {success_count}/{total}]"

        lines = [f"{status} 批量子任务完成 ({success_count}/{total} 成功)。", ""]

        for r in results:
            lines.append(f"## 子任务: {r.get('sub_id', '')}")
            lines.append(f"目标: {r.get('goal', '')}")
            lines.append(
                f"循环: {r.get('loops', 0)} | Token: {r.get('tokens', 0)} "
                f"| 耗时: {r.get('elapsed_ms', 0) / 1000:.1f}s"
            )
            lines.append(f"结果: {truncate_text(r.get('summary', ''), 1500)}")
            if not r.get("success") and r.get("error"):
                lines.append(f"错误: {r['error']}")
            lines.append("")

        return "\n".join(lines)
