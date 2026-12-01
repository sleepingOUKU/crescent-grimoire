"""DelegationWatcher — 原生 delegation 父任务唤醒器（设计大纲 §4.5.2）。

职责：
- 监听子任务终态事件（SUB_AGENT_END，携带 delegation_id），按 child_task_ids
  聚合；全部终态后父任务重新入队，触发新的汇总 agent_loop。
- 汇总 loop 将子任务结果**作为派发轮的工具结果**补写进 `loop.executes`（与普通
  工具同路：进上下文、参与折叠与 S1 截断）；`loop.delegations` 只给前端。
- **无墙钟超时**：终止保证来自各子任务自身 max_loops（必然终态）+ 父任务
  共享轮数预算（每次唤醒消耗一轮，预算耗尽正常收尾）。
- 进程重启恢复：启动扫描 `waiting_children` 父任务重建监听（惰性方案：子任务
  终态事件触发时校验父任务状态后登记），delegation_id 幂等保证不重复创建。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from crescent.core.event_bus import EventType
from crescent.models.task import TaskStatus

logger = logging.getLogger(__name__)

#: 子任务终态（必然到达，复用 max_loops 机制）
_TERMINAL_STATUSES = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}


class DelegationWatcher:
    """监听 delegation 子任务终态，聚合后唤醒等待中的父任务。"""

    #: 父任务重新入队被拒（会话队列深度上限）后的有限次退避重试次数与基数延迟
    _WAKE_RETRY_ATTEMPTS = 3
    _WAKE_RETRY_BASE_DELAY = 1.0

    def __init__(
        self,
        event_bus,
        task_queue,
        storage_manager,
        blob_store=None,
        compression_config=None,
    ) -> None:
        self._event_bus = event_bus
        self._task_queue = task_queue
        self._storage = storage_manager
        # 子结果回填与工具结果同策略：超阈值存 blob，上下文只留预览 + ref_id
        self._blob_store = blob_store
        self._compression_config = compression_config
        # delegation_id -> {parent_task_id, children:{sub_id: task_id}, finished:set, results:{}}
        self._pending: dict[str, dict] = {}
        #: 正在唤醒中的 delegation_id（事件路径与启动恢复路径并发触发时去重）
        self._waking: set[str] = set()
        self._wake_retry_attempts = self._WAKE_RETRY_ATTEMPTS
        self._wake_retry_base_delay = self._WAKE_RETRY_BASE_DELAY
        self._registered = False

    # ── 生命周期 ────────────────────────────────────────────

    def register(self) -> None:
        """订阅子任务终态事件（幂等）。"""
        if self._registered:
            return
        self._event_bus.subscribe(EventType.SUB_AGENT_END, self._on_sub_agent_end)
        self._registered = True

    def track(
        self,
        delegation_id: str,
        parent_task_id: str,
        child_task_ids: list[str],
        workspace_id: str,
    ) -> None:
        """登记一个 delegation（父任务提交时由 TaskAgent 调用）。"""
        # 事件使用子任务 metadata 中的 sub_id（例如 beijing），不能用完整
        # task_id 的尾段（例如 0_beijing）作为 key，否则终态永远无法匹配。
        children = {cid: cid for cid in child_task_ids}
        self._pending[delegation_id] = {
            "parent_task_id": parent_task_id,
            # 父/子任务同工作区，后续回存读取按它直读（免全工作区扫描）
            "workspace_id": workspace_id,
            "children": children,
            "finished": set(),
            "results": {},
        }
        logger.debug(
            "DelegationWatcher 登记: delegation_id=%s, parent=%s, children=%d",
            delegation_id,
            parent_task_id,
            len(children),
        )

    async def recover(self) -> None:
        """启动恢复：扫描 waiting_children 父任务，重建监听并唤醒已全部终态者。

        进程重启后 `_pending` 为空；已全部完成的子任务不会再发终态事件，
        必须靠扫描补偿（惰性方案以外的一次性兜底）。
        """
        try:
            tasks = await self._storage.list_tasks_by_status(TaskStatus.WAITING_CHILDREN)
        except Exception as e:  # noqa: BLE001
            logger.debug("DelegationWatcher.recover 扫描失败: %s", e)
            return
        for task in tasks:
            await self._rebuild_from_task(task)

    # ── 事件处理 ────────────────────────────────────────────

    async def _on_sub_agent_end(self, event: dict) -> None:
        delegation_id = event.get("delegation_id")
        if not delegation_id:
            return  # 旧 spawn 子任务无 delegation_id，不参与唤醒
        pending = self._pending.get(delegation_id)
        if pending is None:
            # 惰性恢复：事件驱动时校验父任务状态后登记
            pending = await self._lazy_track(event)
            if pending is None:
                return
        child_task_id = event.get("task_id", "")
        child_key = child_task_id if child_task_id in pending["children"] else ""
        if not child_key:
            # 兼容旧事件：旧事件只有 sub_id，需要与子任务 metadata 中的
            # sub_id 对应的 task_id 建立关联。
            event_sub_id = event.get("sub_id", "")
            for cid in pending["children"]:
                if cid.rsplit("_", 1)[-1] == event_sub_id:
                    child_key = cid
                    break
        if not child_key:
            logger.warning(
                "DelegationWatcher 收到未知子任务终态: delegation_id=%s, task_id=%s, sub_id=%s",
                delegation_id,
                child_task_id,
                event.get("sub_id", ""),
            )
            return
        pending["finished"].add(child_key)
        pending["results"][child_key] = event
        logger.debug(
            "DelegationWatcher 子任务终态: delegation_id=%s, sub_id=%s, %d/%d",
            delegation_id,
            event.get("sub_id", child_key),
            len(pending["finished"]),
            len(pending["children"]),
        )
        if pending["children"] and pending["finished"] >= set(pending["children"]):
            await self._wake_parent(delegation_id, pending)

    async def _lazy_track(self, event: dict):
        """惰性登记：重启后首个子任务终态事件到达时，从父任务重建 delegation 记录。"""
        parent_id = event.get("parent_task_id")
        if not parent_id:
            return None
        workspace_id = event.get("workspace_id") or ""
        if not workspace_id:
            return None
        try:
            task = await self._storage.get_task(parent_id, workspace_id)
        except Exception as e:  # noqa: BLE001
            logger.debug("DelegationWatcher 惰性登记读取父任务失败: %s", e)
            return None
        if task is None or task.status != TaskStatus.WAITING_CHILDREN:
            return None
        return await self._rebuild_from_task(task)

    async def _rebuild_from_task(self, task):
        """从父任务的 delegation 记录重建 pending 状态。"""
        rebuilt = None
        for d in task.metadata.get("delegations") or []:
            delegation_id = d.get("delegation_id")
            if not delegation_id or d.get("status") not in ("queued", "running"):
                continue
            children = {cid: cid for cid in d.get("child_task_ids", [])}
            if not children:
                continue
            pending = {
                "parent_task_id": task.task_id,
                # 子任务与父任务同工作区，后续回存读取按它直读
                "workspace_id": task.workspace_id,
                "children": children,
                "finished": set(),
                "results": {},
            }
            # 用子任务当前状态预填充已完成集合
            for child_key, cid in children.items():
                try:
                    child = await self._storage.get_task(cid, task.workspace_id)
                except Exception:  # noqa: BLE001
                    child = None
                if child is not None and child.status in _TERMINAL_STATUSES:
                    pending["finished"].add(child_key)
                    # 恢复路径直接从存储读，result 本就是全文——此处不得再截断，
                    # 否则重启后的汇总输入比正常路径更短（docs/设计文档/执行层.md）
                    full_result = child.result or ""
                    pending["results"][child_key] = {
                        "sub_id": child.metadata.get("sub_id", child_key),
                        "goal": child.description,
                        "success": child.status == TaskStatus.COMPLETED,
                        "summary": full_result or "任务完成",
                        "result_chars": len(full_result),
                        "error": child.error or "",
                        "delegation_id": delegation_id,
                    }
            self._pending[delegation_id] = pending
            rebuilt = pending
            if pending["children"] and pending["finished"] >= set(pending["children"]):
                await self._wake_parent(delegation_id, pending)
        return rebuilt

    # ── 唤醒 ────────────────────────────────────────────────

    async def _wake_parent(self, delegation_id: str, pending: dict) -> None:
        """全部子任务终态：注入子任务结果 → 父任务重新入队 → 汇总 agent_loop。

        幂等与可恢复（docs/设计文档/执行层.md）：

        - 同一 delegation 的并发唤醒被 ``_waking`` 去重（事件路径与启动恢复
          路径可能同时触发）。
        - 父任务状态与 delegation 标记**只在入队成功后**才改写。入队被拒时父任务
          保持 ``WAITING_CHILDREN``、delegation 保持 ``queued/running``，这正是
          :meth:`recover` 的扫描条件，重启后仍能重建并重试；同时 ``_pending``
          保留登记，不把父任务变成无主的孤儿。
        - 入队被拒是会话队列深度上限导致的瞬时状态（队列会随任务完成而排空），
          故在进程内做有限次退避重试，避免非必要地依赖重启兜底。
        """
        if delegation_id in self._waking:
            logger.debug(
                "DelegationWatcher 唤醒已在进行中，跳过重复触发: delegation_id=%s",
                delegation_id,
            )
            return
        self._waking.add(delegation_id)
        try:
            await self._do_wake_parent(delegation_id, pending)
        finally:
            self._waking.discard(delegation_id)

    async def _do_wake_parent(self, delegation_id: str, pending: dict) -> None:
        logger.info(
            "DelegationWatcher 开始唤醒父任务: delegation_id=%s, parent=%s, children=%s",
            delegation_id,
            pending.get("parent_task_id"),
            list(pending.get("children", {}).values()),
        )
        parent = await self._storage.get_task_with_loops(
            pending["parent_task_id"], pending.get("workspace_id", "")
        )
        if parent is None:
            logger.error(
                "DelegationWatcher: 父任务不存在，无法唤醒 task_id=%s",
                pending["parent_task_id"],
            )
            self._pending.pop(delegation_id, None)
            return

        # 幂等：该 delegation 已被前一次唤醒标记完成（并发/重入），不再重复入队
        for d in parent.metadata.get("delegations") or []:
            if d.get("delegation_id") == delegation_id and d.get("status") == "completed":
                logger.info(
                    "DelegationWatcher 该 delegation 已唤醒过，跳过: delegation_id=%s, parent=%s",
                    delegation_id,
                    parent.task_id,
                )
                self._pending.pop(delegation_id, None)
                return

        # 批次终态：通知前端子 Agent 卡片收尾（必须在唤醒之前，见 _publish_batch_end）
        await self._publish_batch_end(delegation_id, pending, parent)

        # 汇总子任务结果（作为派发轮的工具结果，见 _write_child_results_to_loop）
        # 必须先从存储取回完整 result：SUB_AGENT_END 事件里的 summary 是给
        # WebSocket 展示用的受控摘要（500 字符），父 Agent 的输入不能建立在它
        # 之上，否则汇总结论会误判为「子结果被截断」（docs/设计文档/执行层.md）
        await self._hydrate_full_results(pending)
        await self._write_child_results_to_loop(parent, delegation_id, pending)
        # 入队成功前不改写 delegation 状态：保留 queued/running 使 recover() 可重建
        parent.status = TaskStatus.RUNNING

        from crescent.execution.task_queue import QueueEntry

        entry = QueueEntry(
            task_id=parent.task_id,
            user_id=parent.user_id,
            session_id=parent.session_id,
            description=parent.description,
            priority=1,
            task=parent,
        )

        submit_result: dict = {}
        attempts = max(1, self._wake_retry_attempts)
        for attempt in range(1, attempts + 1):
            try:
                submit_result = await self._task_queue.submit(entry)
            except Exception as e:  # noqa: BLE001
                logger.exception("DelegationWatcher 父任务入队异常: %s", e)
                submit_result = {"status": "rejected", "reason": f"exception: {e}"}
            if submit_result.get("status") != "rejected":
                break
            if attempt < attempts:
                delay = self._wake_retry_base_delay * (2 ** (attempt - 1))
                logger.warning(
                    "DelegationWatcher 父任务重新入队被拒绝，%.1fs 后重试（%d/%d）: "
                    "delegation_id=%s, parent=%s, reason=%s",
                    delay,
                    attempt,
                    attempts,
                    delegation_id,
                    parent.task_id,
                    submit_result.get("reason", "?"),
                )
                await asyncio.sleep(delay)

        if submit_result.get("status") == "rejected":
            # 重试耗尽：不回写任何终态，父任务留在 WAITING_CHILDREN、
            # delegation 留在 queued/running，_pending 也保留登记，等下一次
            # 启动恢复（recover）重建后重试；父任务不会变成孤儿
            logger.error(
                "DelegationWatcher 父任务重新入队最终失败，保留等待态待恢复: "
                "delegation_id=%s, parent=%s, result=%s",
                delegation_id,
                parent.task_id,
                submit_result,
            )
            return

        # 入队成功：此时才落 delegation 完成标记与父任务状态
        now = datetime.now().isoformat()
        for d in parent.metadata.get("delegations") or []:
            if d.get("delegation_id") == delegation_id:
                d["status"] = "completed"
                d["completed_at"] = now
        await self._storage.save_task(parent)
        self._pending.pop(delegation_id, None)
        logger.info(
            "DelegationWatcher 唤醒父任务: task_id=%s, delegation_id=%s, status=%s",
            parent.task_id,
            delegation_id,
            submit_result.get("status", "?"),
        )

    async def _write_child_results_to_loop(
        self, parent, delegation_id: str, pending: dict
    ) -> None:
        """把子 Agent 结果作为工具结果补写进**派发轮** loop。

        子 Agent 的执行情况（``loop.delegations``）只给前端；但**结果**必须和普通
        工具一样进上下文、走压缩，且必须落在派发那一轮上——否则结果只能以独立消息
        挂在历史之外，每批唤醒都会改动该位置，打断其后的全部前缀缓存（KV 断裂）。
        唤醒时子任务已全部终态，结果一次性可得，正好补齐该轮。

        落盘用「同 loop_index 追加一条更新事件」：task_loop.jsonl 保持 append-only
        O(1)，读者按 loop_index 去重取最后一条（StoreTask.get_task_with_loops）。
        幂等：该 delegation 已补写过则跳过（重试/重入/重启恢复都安全）。
        """
        from crescent.execution.agent_parts.result_persister import loop_to_event
        from crescent.execution.task_agent import SPAWN_SUB_TASKS
        from crescent.models.task import loop_executes

        loop_index = self._delegation_loop_index(parent, delegation_id)
        loop = next(
            (
                item
                for item in (parent.agent_loops or [])
                if int(getattr(item, "loop_index", -1)) == loop_index
            ),
            None,
        )
        if loop is None:
            logger.warning(
                "DelegationWatcher 未找到派发轮，子结果无法回填: delegation_id=%s, "
                "parent=%s, loop_index=%d",
                delegation_id,
                parent.task_id,
                loop_index,
            )
            return

        executes = list(loop_executes(loop))
        if any(ex.get("delegation_id") == delegation_id for ex in executes):
            return

        results = pending.get("results") or {}
        total = len(results)
        success_count = sum(1 for r in results.values() if r.get("success"))
        entry = {
            "tool_name": SPAWN_SUB_TASKS,
            "tool_params": self._delegation_tool_params(parent, loop, delegation_id),
            "tool_result": await self._blobify_child_results(
                parent, self._format_child_results(results)
            ),
            "success": bool(total) and success_count == total,
            "error": "" if success_count == total else f"{total - success_count} 个子任务失败",
            # 幂等标记：重试/重入/重启恢复不重复补写同一条
            "delegation_id": delegation_id,
        }
        loop.executes = executes + [entry]
        if not loop.execute:
            # `execute` 是本轮首条执行的快捷视图（旧数据兼容），与 executes 同步
            loop.execute = entry
        await self._storage.append_task_event(parent, loop_to_event(loop))
        logger.info(
            "DelegationWatcher 子结果已回填派发轮: parent=%s, delegation_id=%s, "
            "loop_index=%d, children=%d, success=%d",
            parent.task_id,
            delegation_id,
            loop_index,
            total,
            success_count,
        )

    async def _blobify_child_results(self, parent, text: str) -> str:
        """子结果超阈值时存 blob，返回预览 + `read_blob` 提示（与工具结果同策略）。

        子结果可能一次聚合多个子 Agent 的长文，是「一次顶爆窗口」的唯一来源，
        故与 ToolManager._maybe_blobify 用同一阈值/预览长度与同一提示文案。
        blob_store 不可用时按原文回填（保命路径，不因基础设施缺失丢内容）。
        """
        if self._blob_store is None or self._compression_config is None:
            return text
        threshold = self._compression_config.blob_threshold
        if len(text) <= threshold:
            return text
        try:
            blob_id = await self._blob_store.save(
                workspace_id=parent.workspace_id,
                content=text,
                tool_name="spawn_sub_tasks",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "DelegationWatcher 子结果 blob 化失败，按原文回填: parent=%s, error=%s",
                parent.task_id,
                e,
            )
            return text
        original_len = len(text)
        preview_chars = self._compression_config.blob_preview_chars
        logger.debug(
            "DelegationWatcher 子结果 blob 化: parent=%s, blob_id=%s, original_len=%d",
            parent.task_id,
            blob_id,
            original_len,
        )
        return (
            f"{text[:preview_chars]}...\n"
            f"[内容已存储为 blob，共 {original_len} 字符，"
            f'使用 read_blob(ref_id="{blob_id}") 查看完整内容]'
        )

    @staticmethod
    def _delegation_tool_params(parent, loop, delegation_id: str) -> dict:
        """构造回填 execute 的工具入参（与 spawn_sub_tasks 的声明形态对齐）。"""
        agents: list[dict] = []
        for d in parent.metadata.get("delegations") or []:
            if d.get("delegation_id") != delegation_id:
                continue
            for a in d.get("agents") or []:
                agents.append(
                    {
                        "id": str(a.get("sub_id") or a.get("id") or ""),
                        "goal": str(a.get("goal") or ""),
                    }
                )
            break
        max_parallel = 3
        for d in loop.delegations or []:
            if d.get("delegation_id") == delegation_id:
                try:
                    max_parallel = int(d.get("max_parallel") or 3)
                except (TypeError, ValueError):
                    max_parallel = 3
                break
        return {"agents": agents, "max_parallel": max_parallel}

    async def _publish_batch_end(self, delegation_id: str, pending: dict, parent) -> None:
        """发布批次终态事件，让前端子 Agent 卡片收尾。

        delegation 路径此前**没有** ``SUB_AGENTS_BATCH_END`` 发布者（全仓仅有 spawn
        路径的 ``_publish_spawn_batch_end``），前端批次头徽标的「执行中」因此永远
        不被关闭——子项已全部 ✓ 之后仍停在「执行中」。

        **在唤醒父任务之前发布**：批次完成是子任务的事实，与父任务能否成功重新
        入队无关。若放在入队成功之后，入队最终失败时徽标又会挂回原样，恰是本次要
        修的症状。重复发布无害——前端对该事件幂等（覆盖徽标文案与样式类）。

        ``parent is None``（父任务已不存在）时不发布：拿不到 session_id，而前端
        要靠 ``parent_task_id + session_id + loop_index`` 三项定位容器，宁可不发也
        不能猜。
        """
        results = pending.get("results") or {}
        display: list[dict] = []
        # 按子任务声明顺序投影：保证前端 total 恒等于批次规模、顺序与卡片一致
        for child_key in pending.get("children", {}):
            entry = results.get(child_key) or {}
            # 只投影 sub_id / success —— 前端仅用它们算 ok/total。
            # 绝不能原样发 pending["results"]：其中的 summary 会被
            # _hydrate_full_results 换成**完整** result（可能上万字符），那是父
            # Agent 的汇总输入，而 WS 展示载荷必须保持有界（§10.4）。
            display.append(
                {
                    "sub_id": entry.get("sub_id", child_key),
                    "success": bool(entry.get("success")),
                }
            )
        await self._event_bus.publish(
            EventType.SUB_AGENTS_BATCH_END,
            {
                "results": display,
                "parent_task_id": parent.task_id,
                "session_id": parent.session_id,
                "loop_index": self._delegation_loop_index(parent, delegation_id),
                "delegation_id": delegation_id,
            },
        )
        logger.debug(
            "DelegationWatcher 批次终态事件已发布: delegation_id=%s, parent=%s, %d/%d 成功",
            delegation_id,
            parent.task_id,
            sum(1 for r in display if r["success"]),
            len(display),
        )

    @staticmethod
    def _delegation_loop_index(parent, delegation_id: str) -> int:
        """取该 delegation 所属的父任务轮次（前端靠它与容器 ``data-loop-index`` 对齐）。

        容器创建时用的是 ``SUB_AGENTS_BATCH_START`` 的 ``loop_index``（= 提交该
        delegation 的父任务轮次，由 ``_record_delegation_submission`` 落进 metadata）。
        此处必须取同一个来源的值，否则 ``findSubAgentBatch`` 定位不到容器，
        批次头依然收不了尾。
        """
        for d in parent.metadata.get("delegations") or []:
            if d.get("delegation_id") == delegation_id:
                return int(d.get("loop_index") or 0)
        return 0

    async def _hydrate_full_results(self, pending: dict) -> None:
        """用存储中的**完整** result 覆盖 pending 里的展示摘要。

        SUB_AGENT_END 事件携带的 ``summary`` 同时服务 WebSocket 展示，必须保持
        有界（500 字符）；但父任务汇总 loop 的输入要求完整。两者长度需求不同，
        因此以任务 ID 为凭据回到存储取全文（docs/设计文档/执行层.md）。

        ``pending["results"]`` 缺条目时**按存储补建**：终态事件可能因订阅时序或
        重入未落到本批次记录上（重启恢复尤其如此），此时若直接跳过，子结果会
        静默丢失，父 Agent 只能看到「无子任务结果」。

        读取失败时保留已有条目并显式告警——宁可让父 Agent 看到一段可能被截断的
        结果，也不能因一次读盘失败丢掉整个子结果。
        """
        for child_key in list(pending.get("children", {})):
            entry = pending["results"].get(child_key)
            try:
                child = await self._storage.get_task(child_key, pending.get("workspace_id", ""))
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "DelegationWatcher 读取子任务完整结果失败，沿用已有条目: child=%s, err=%s",
                    child_key,
                    e,
                )
                continue
            if child is None:
                logger.warning(
                    "DelegationWatcher 子任务不存在，沿用已有条目（可能被截断）: child=%s",
                    child_key,
                )
                continue
            if entry is None:
                entry = {
                    "sub_id": (child.metadata or {}).get("sub_id", child_key),
                    "goal": child.description,
                    "success": child.status == TaskStatus.COMPLETED,
                    "summary": child.result or "任务完成",
                    "error": child.error or "",
                    "delegation_id": (child.metadata or {}).get("delegation_id", ""),
                }
                pending["results"][child_key] = entry
                logger.info(
                    "DelegationWatcher 按存储补建子结果条目: child=%s, status=%s",
                    child_key,
                    child.status,
                )
            full = child.result or ""
            if full:
                entry["summary"] = full
            entry["result_chars"] = len(full)
            entry["goal"] = entry.get("goal") or child.description
            if not entry.get("error"):
                entry["error"] = child.error or ""
            # 结果完整性标记：模型正常收尾 vs 服务端截断/循环保护终止
            # （docs/设计文档/执行层.md）
            child_meta = child.metadata or {}
            entry["incomplete_reason"] = child_meta.get("incomplete_reason", "")
            entry["loop_guard"] = child_meta.get("loop_guard") or {}
            logger.debug(
                "DelegationWatcher 子结果补全: child=%s, chars=%d, incomplete=%s",
                child_key,
                len(full),
                entry["incomplete_reason"] or "-",
            )

    @staticmethod
    def _format_child_results(results: dict) -> str:
        """格式化子任务结果为 LLM 可读的汇总输入（按 sub_id 排序稳定输出）。

        显式给出结果长度与完整性标记：父 Agent 若仍感觉内容不全，可据此区分
        「模型自身给出的结论」「服务端截断（finish=length）」「循环保护终止」，
        而不是笼统地报告结果被截断（§5.4、§10.7）。
        """
        lines: list[str] = []
        for sub_id in sorted(results):
            r = results[sub_id] or {}
            goal = r.get("goal", "")
            summary = r.get("summary", "")
            error = r.get("error", "")
            success = r.get("success", False)
            status = "成功" if success else "失败"
            chars = r.get("result_chars")
            lines.append(f"## 子 Agent: {sub_id}")
            if goal:
                lines.append(f"目标: {goal}")
            lines.append(f"状态: {status}" + (f"（结果 {chars} 字符）" if chars is not None else ""))
            incomplete = r.get("incomplete_reason", "")
            if incomplete == "finish_length":
                lines.append("完整性: 结果被服务端长度上限截断（已尝试一次受限续写）")
            guard = r.get("loop_guard") or {}
            if guard.get("triggered"):
                detail = guard.get("reason") or "force_stop"
                lines.append(
                    f"执行终止: 循环保护介入（{detail}"
                    f"{'，发生在截断之后' if guard.get('after_truncation') else ''}）"
                )
            if summary:
                lines.append(f"结果: {summary}")
            if error:
                lines.append(f"错误: {error}")
            lines.append("")
        return "\n".join(lines) or "（无子任务结果）"
