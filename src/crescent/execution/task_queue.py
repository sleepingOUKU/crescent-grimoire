"""TaskQueue — 任务并发控制与排队。

通过全局并发槽位控制 TaskAgent 最大并发数，并叠加会话级门闩：
同一 session_id 同一时刻最多 1 个任务在执行（会话级串行，
见 docs/其他文档/会话级任务串行与多任务队列设计.md）。
队列状态通过 queue.jsonl 持久化，支持重启恢复。

设计文档: docs/设计文档/执行层.md §4
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from crescent.core.event_bus import EventType
from crescent.models.task import Task

if TYPE_CHECKING:
    from crescent.core.event_bus import EventBus
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)


@dataclass
class QueueEntry:
    """队列条目。"""

    task_id: str
    user_id: str
    session_id: str
    description: str
    priority: int = 1  # 0=HIGH, 1=NORMAL, 2=LOW
    enqueued_at: str = ""
    status: str = "queued"  # "queued" | "dequeued" | "completed" | "failed" | "interrupted"
    task: Task | None = None  # 供 executor 回调使用
    # ── delegation 组级调度域（docs/设计文档/执行层.md）──
    # 非空时：跳过会话门闩，改受本组并发上限约束，使同批次子 Agent 可真并发，
    # 同时仍正常占用全局槽位。
    # 为空时：保持原有「同 session 同一时刻最多一个任务」语义。
    # 注意不要另设 bypass 布尔值——「跳过门闩」与「受组上限约束」必须同时成立，
    # 否则会退化为无约束并发。
    concurrency_group: str = ""
    max_concurrent_in_group: int = 0  # 0 = 回落到全局 max_concurrent


# 任务执行回调签名
TaskExecutor = Callable[..., Awaitable[Any]]

#: 一次运行「有结论」的事件：只有它们才写定时任务执行记录。
#: enqueued/dequeued/updated 是过程事件，写进执行记录只会让历史里出现半截运行。
_TERMINAL_EVENTS = frozenset({"completed", "failed", "interrupted", "cancelled"})


def _elapsed_ms(start: str, end: str) -> int | None:
    """两个 ISO 时间戳相差的毫秒数；解析失败返回 None（前端显示 '-'）。"""
    try:
        delta = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return None
    return max(0, int(delta.total_seconds() * 1000))


class TaskQueue:
    """任务并发控制中枢。

    职责:
        - 全局并发槽位控制并发上限
        - 会话级门闩：同一 session 同时最多 1 个任务运行，后来者排队
        - 会话队列深度限制（priority=0 定时任务豁免）
        - 入队/出队管理（按 priority + created_at 排序）
        - queue.jsonl 持久化
        - 重启恢复（从 JSONL 重建队列状态）
        - 防饥饿（低优先级等待超时自动提升）

    调用链路:
        SessionManager → TaskQueue.submit(task)
        → 有空位且会话空闲 → TaskAgent.execute_stream(task)
        → 无空位或会话忙 → enqueue(task) → queue.jsonl
        TaskAgent 完成 → on_task_completed(task_id) → release → dequeue next
    """

    def __init__(
        self,
        storage_manager: StorageManager,
        event_bus: EventBus,
        max_concurrent: int = 3,
        max_waiting_per_session: int = 3,
    ) -> None:
        self._storage = storage_manager
        self._event_bus = event_bus
        self._max_concurrent = max_concurrent
        self._available_slots = max_concurrent
        # 会话队列深度上限（单会话排队任务数）；priority=0 的定时任务豁免
        self._max_waiting_per_session = max(0, max_waiting_per_session)
        self._lock = asyncio.Lock()
        self._waiting: list[QueueEntry] = []
        self._running: dict[str, QueueEntry] = {}  # task_id → entry
        self._finishing: dict[str, QueueEntry] = {}  # task_id → 已取消但仍在收尾的执行中条目
        self._executor: TaskExecutor | None = None
        self._cancel_events: dict[str, asyncio.Event] = {}  # task_id → cancel event
        self._resume_events: dict[str, asyncio.Event] = {}  # task_id → resume event
        self._session_running: dict[str, str] = {}  # session_id → 运行中的 task_id（会话门闩）
        # concurrency_group → 组内运行中任务数（delegation 组级调度域，见 QueueEntry）
        self._group_running: dict[str, int] = {}

    # -- 初始化 --

    def set_executor(self, executor: TaskExecutor) -> None:
        """设置任务执行回调函数。"""
        self._executor = executor

    async def initialize(self) -> None:
        """初始化: 从 queue.jsonl 恢复队列状态,并尝试调度恢复的任务。"""
        await self._recover_from_journal()
        # 恢复的任务已入队,若有空闲槽位则立即调度(重启恢复后不等待首个完成事件)
        if self._waiting:
            await self._dequeue_next()

    async def _recover_from_journal(self) -> None:
        """从 queue.jsonl 重建队列状态（重启恢复）。

        算法: 按 ts 排序所有事件，逐行处理:
        - enqueued → 加入 waiting
        - dequeued → waiting → running
        - completed/failed → 从 running 移除
        - interrupted → 从 running/waiting 移除
        """
        events = await self._storage.get_queue_events()
        if not events:
            return

        # 按 ts 排序
        sorted_events = sorted(events, key=lambda e: e.get("ts", ""))

        for ev in sorted_events:
            event_type = ev.get("event", "")
            task_id = ev.get("task_id", "")
            if not task_id:
                continue

            if event_type == "enqueued":
                entry = QueueEntry(
                    task_id=task_id,
                    user_id=ev.get("user_id", ""),
                    session_id=ev.get("session_id", ""),
                    description=ev.get("description", ""),
                    priority=ev.get("priority", 1),
                    enqueued_at=ev.get("ts", ""),
                    status="queued",
                    # delegation 组级调度域随事件恢复（docs/设计文档/执行层.md）
                    concurrency_group=ev.get("concurrency_group", ""),
                    max_concurrent_in_group=ev.get("max_concurrent_in_group", 0),
                )
                self._waiting.append(entry)

            elif event_type == "dequeued":
                # Move from waiting to running
                self._waiting = [e for e in self._waiting if e.task_id != task_id]
                self._running[task_id] = QueueEntry(
                    task_id=task_id,
                    user_id=ev.get("user_id", ""),
                    session_id=ev.get("session_id", ""),
                    description=ev.get("description", ""),
                    status="running",
                    concurrency_group=ev.get("concurrency_group", ""),
                    max_concurrent_in_group=ev.get("max_concurrent_in_group", 0),
                )

            elif event_type in ("completed", "failed", "cancelled"):
                self._running.pop(task_id, None)
                self._waiting = [e for e in self._waiting if e.task_id != task_id]

            elif event_type == "interrupted":
                self._running.pop(task_id, None)
                self._waiting = [e for e in self._waiting if e.task_id != task_id]

            elif event_type == "updated":
                # 排队任务描述被修改（update_waiting_task），同步到等待条目
                for e in self._waiting:
                    if e.task_id == task_id:
                        e.description = ev.get("description", e.description)
                        break

        # 将 running 状态的任务视为需要恢复（标记为高优先级重新入队）
        for task_id, entry in list(self._running.items()):
            entry.priority = 0  # HIGH priority for recovery
            entry.status = "queued"
            self._waiting.append(entry)
        self._running.clear()
        # 恢复后无任务在运行，组级计数一并清零；重新调度时由 _try_execute 重建
        # （条目已带回 concurrency_group / max_concurrent_in_group）
        self._group_running.clear()

        if self._waiting:
            logger.info("Recovered %d queued tasks from journal", len(self._waiting))

    # -- 提交与调度 --

    async def submit(self, entry: QueueEntry) -> dict[str, Any]:
        """提交任务。

        Returns:
            {"status": "running"} 或 {"status": "queued", "position": N}
            或 {"status": "rejected", "reason": "session_queue_full", "waiting": N}
        """
        entry.enqueued_at = datetime.now().isoformat()
        acquired = await self._try_execute(entry)
        if acquired:
            logger.info("[TaskQueue] 任务立即执行: task_id=%s", entry.task_id)
            return {"status": "running", "task_id": entry.task_id}

        # 会话队列深度检查（在入队前，避免被拒条目写入恢复日志后重启复活；
        # priority=0 定时任务豁免，允许插队，见多任务队列设计 §6.3）
        if entry.priority > 0 and self._max_waiting_per_session > 0:
            waiting_count = sum(
                1 for e in self._waiting if e.session_id == entry.session_id
            )
            if waiting_count >= self._max_waiting_per_session:
                logger.warning(
                    "[TaskQueue] 会话队列已满，拒绝入队: session_id=%s, waiting=%d, task_id=%s",
                    entry.session_id,
                    waiting_count,
                    entry.task_id,
                )
                return {
                    "status": "rejected",
                    "reason": "session_queue_full",
                    "waiting": waiting_count,
                }

        entry.status = "queued"
        self._waiting.append(entry)
        await self._append_event("enqueued", entry)
        # 位次为会话内排队位次(与 get_waiting_for_session 口径一致),避免跨会话任务虚高
        session_entries = sorted(
            (e for e in self._waiting if e.session_id == entry.session_id),
            key=lambda e: (e.priority, e.enqueued_at),
        )
        position = next(
            (i for i, e in enumerate(session_entries, 1) if e.task_id == entry.task_id),
            len(session_entries),
        )
        logger.info(
            "[TaskQueue] 任务排队: task_id=%s, session_id=%s, position=%d, available_slots=%d",
            entry.task_id,
            entry.session_id,
            position,
            self._available_slots,
        )
        await self._event_bus.publish(
            EventType.QUEUE_STATUS_UPDATE,
            {
                "action": "enqueued",
                "task_id": entry.task_id,
                "position": position,
                "description": entry.description,
            },
        )
        return {"status": "queued", "task_id": entry.task_id, "position": position}

    async def _try_execute(self, entry: QueueEntry) -> bool:
        """尝试获取并发槽位并执行任务（叠加调度域检查）。

        Returns:
            True 表示获取成功并开始执行；False 表示需要排队。

        调度域（docs/设计文档/执行层.md）：
        - `concurrency_group` 非空（delegation 子任务）→ 跳过会话门闩，改受组内
          并发上限约束。子任务的 session_id 继承自父任务，若走会话门闩会被压成
          串行，导致声明的 max_parallel 形同虚设。
        - 为空（普通任务）→ 保持「同一 session 同一时刻最多一个任务」原语义。
        两者都必须占用全局槽位。
        """
        async with self._lock:
            if self._available_slots <= 0:
                logger.debug(
                    "[TaskQueue] 无空位: available=0, waiting=%d", len(self._waiting)
                )
                return False
            if entry.concurrency_group:
                limit = entry.max_concurrent_in_group or self._max_concurrent
                running_in_group = self._group_running.get(entry.concurrency_group, 0)
                if running_in_group >= limit:
                    logger.debug(
                        "[TaskQueue] 组内已满，排队等待: group=%s, running=%d/%d",
                        entry.concurrency_group,
                        running_in_group,
                        limit,
                    )
                    return False
            # 会话门闩：同一 session 已有任务在跑（含收尾中）则排队，即使全局有空位
            elif entry.session_id and entry.session_id in self._session_running:
                logger.debug(
                    "[TaskQueue] 会话忙，排队等待: session_id=%s, running_task=%s",
                    entry.session_id,
                    self._session_running[entry.session_id],
                )
                return False
            self._available_slots -= 1
            if entry.concurrency_group:
                self._group_running[entry.concurrency_group] = (
                    self._group_running.get(entry.concurrency_group, 0) + 1
                )
            elif entry.session_id:
                self._session_running[entry.session_id] = entry.task_id
        entry.status = "dequeued"
        self._running[entry.task_id] = entry
        self._cancel_events[entry.task_id] = asyncio.Event()
        self._resume_events[entry.task_id] = asyncio.Event()
        self._resume_events[entry.task_id].set()  # 初始为非暂停状态
        logger.debug(
            "[TaskQueue] 任务出队: task_id=%s, remaining_slots=%d",
            entry.task_id,
            self._available_slots,
        )
        await self._append_event("dequeued", entry)
        asyncio.create_task(self._run_executor(entry))
        return True

    async def _run_executor(self, entry: QueueEntry) -> None:
        """在后台执行任务，完成后释放信号量。"""
        try:
            if self._executor:
                await self._executor(entry)
        except Exception as e:
            logger.error("Task %s failed: %s", entry.task_id, e)
        finally:
            logger.debug("任务执行器完成: task_id=%s", entry.task_id)
            status = "cancelled" if entry.status == "cancelled" else "completed"
            await self.on_task_completed(entry.task_id, status)

    async def _dequeue_next(self) -> None:
        """在空槽与调度域允许范围内，循环取出可执行任务。

        `_try_execute` 可能因并发抢占(槽位/调度域被 submit 占用)而失败,
        失败时必须重新入队,否则任务会从队列中静默消失(仅 queue.jsonl 残留
        enqueued 事件,重启恢复后"复活",表现为任务消失又出现)。

        docs/设计文档/执行层.md 调整三：改为循环填槽。单次只取一个任务时,
        多 delegation 批次交错会拉长排队延迟；循环可在一次完成事件内填满所有
        可用槽位。首次失败即返回,避免无槽位时反复空转。
        """
        while True:
            entry = self._select_next()
            if entry is None:
                return
            self._waiting.remove(entry)
            if not await self._try_execute(entry):
                self._waiting.append(entry)
                logger.debug(
                    "[TaskQueue] 出队失败(槽位/调度域被并发占用),任务重新入队: task_id=%s",
                    entry.task_id,
                )
                return

    def _select_next(self) -> QueueEntry | None:
        """按 priority 升序 + enqueued_at 升序选择下一个可执行任务。

        跳过当前无法执行的条目，避免队首阻塞：
        - delegation 子任务（有 concurrency_group）：组内已满则跳过；
        - 普通任务：会话正忙则跳过（会话级串行）。

        docs/设计文档/执行层.md 调整二：组级约束落地后必须同步补组内已满
        判据，否则会反复选中已满组的条目，其后条目永远取不到。
        """
        if not self._waiting:
            return None
        self._waiting.sort(key=lambda e: (e.priority, e.enqueued_at))
        for entry in self._waiting:
            if entry.concurrency_group:
                limit = entry.max_concurrent_in_group or self._max_concurrent
                if self._group_running.get(entry.concurrency_group, 0) >= limit:
                    continue
                return entry
            if not entry.session_id or entry.session_id not in self._session_running:
                return entry
        return None

    # -- 任务完成 --

    async def on_task_completed(self, task_id: str, status: str = "completed") -> None:
        """任务完成回调: 释放并发槽位与会话门闩 + 触发下一个排队任务。

        通过 ``_running`` / ``_finishing`` 判定释放，保证并发槽位恰好释放一次：
        - 正常运行的任务：从 ``_running`` 移除后释放，并写入 completed/failed 事件。
        - 已被 cancel_task 移出 ``_running`` 的任务：从 ``_finishing`` 移除后仅释放资源，
          cancelled 事件已由 cancel_task 写入，此处不再重复。
        - 重复调用（如 cancel 与 executor finally 竞态）：两者皆为空则直接返回，避免双重释放。
        """
        finished_entry = self._running.pop(task_id, None)
        from_finishing = finished_entry is None
        if from_finishing:
            finished_entry = self._finishing.pop(task_id, None)
            if finished_entry is None:
                logger.debug("任务 %s 已完成释放，跳过重复回调", task_id)
                return
        self._cancel_events.pop(task_id, None)
        self._resume_events.pop(task_id, None)
        async with self._lock:
            self._available_slots += 1
            # 释放调度域占用：与 _available_slots 在同一释放点 +1/-1，直接复用
            # _running/_finishing 提供的「恰好一次」保证（docs/设计文档/执行层.md
            # §10.2）。完成、取消、异常、重复收尾四条路径都必须走到这里，
            # 否则后续同组条目会永久排队。
            if finished_entry.concurrency_group:
                remaining = self._group_running.get(finished_entry.concurrency_group, 0)
                if remaining > 1:
                    self._group_running[finished_entry.concurrency_group] = remaining - 1
                else:
                    # 计数归零或已被释放：清理键，避免字典随批次数无限增长
                    self._group_running.pop(finished_entry.concurrency_group, None)
            # 释放会话门闩（仅当占用者仍是本任务，防止竞态误释放；
            # 跳门闩的 delegation 子任务不会写入 _session_running，天然不误释放）
            elif (
                finished_entry.session_id
                and self._session_running.get(finished_entry.session_id) == task_id
            ):
                self._session_running.pop(finished_entry.session_id, None)
        logger.info(
            "任务完成: task_id=%s, status=%s, available=%d", task_id, status, self._available_slots
        )
        if not from_finishing:
            # 用原始条目写完成事件(带完整 user_id/session_id/description)
            await self._append_event(status, finished_entry)
            await self._event_bus.publish(
                EventType.QUEUE_STATUS_UPDATE,
                {
                    "action": status,
                    "task_id": task_id,
                    "description": finished_entry.description,
                },
            )
        # 取消路径: cancelled 事件已由 cancel_task 写入,此处仅释放资源,
        # 避免 queue.jsonl/事件总线出现重复 cancelled
        await self._dequeue_next()

    # -- 队列管理 --

    async def cancel_task(self, task_id: str) -> bool:
        """取消排队中或运行中的任务。

        排队中: 直接从等待队列移除。
        运行中: 置 cancel_event 信号并将条目移入 _finishing（信号量在
            executor finally 统一释放，避免双重释放；cancel_event 保留到
            executor 结束，避免取消信号在 executor 读取前被弹出而丢失）。
        """
        if task_id in self._running:
            logger.info("取消运行中任务: task_id=%s", task_id)
            entry = self._running.pop(task_id)
            entry.status = "cancelled"
            self._finishing[task_id] = entry
            cancel_event = self._cancel_events.get(task_id)
            if cancel_event:
                cancel_event.set()
            await self._append_event("cancelled", entry)
            await self._event_bus.publish(
                EventType.QUEUE_STATUS_UPDATE,
                {
                    "action": "cancelled",
                    "task_id": task_id,
                    "description": entry.description,
                },
            )
            return True
        for entry in self._waiting:
            if entry.task_id == task_id:
                self._waiting.remove(entry)
                entry.status = "cancelled"
                logger.info("取消排队中任务: task_id=%s", task_id)
                await self._append_event("cancelled", entry)
                await self._event_bus.publish(
                    EventType.QUEUE_STATUS_UPDATE,
                    {
                        "action": "cancelled",
                        "task_id": task_id,
                        "description": entry.description,
                    },
                )
                return True
        logger.warning("取消任务失败: task_id=%s 未找到", task_id)
        return False

    def get_cancel_event(self, task_id: str) -> asyncio.Event | None:
        """获取任务的取消事件（供 executor 传递给 TaskAgent）。"""
        return self._cancel_events.get(task_id)

    def get_resume_event(self, task_id: str) -> asyncio.Event | None:
        """获取任务的暂停/恢复事件（供路由层调用）。"""
        return self._resume_events.get(task_id)

    # -- 会话级查询与操作（多任务队列设计 §3.4）--

    def session_busy(self, session_id: str) -> bool:
        """会话是否有任务正在执行（含取消收尾中）。"""
        return bool(session_id) and session_id in self._session_running

    def get_session_running_task(self, session_id: str) -> str | None:
        """获取会话当前运行中的 task_id（无则 None）。"""
        return self._session_running.get(session_id)

    def get_waiting_for_session(self, session_id: str) -> list[QueueEntry]:
        """获取会话的排队任务列表（按执行顺序排序）。"""
        entries = [e for e in self._waiting if e.session_id == session_id]
        entries.sort(key=lambda e: (e.priority, e.enqueued_at))
        return entries

    async def update_waiting_task(self, task_id: str, new_description: str) -> bool:
        """修改排队中任务的描述（仅允许排队态，运行中任务请用干预）。

        同步写入 queue.jsonl（updated 事件），重启恢复时保留修改。
        """
        for entry in self._waiting:
            if entry.task_id == task_id:
                entry.description = new_description
                if entry.task is not None:
                    entry.task.description = new_description
                await self._append_event("updated", entry)
                # 会话内位次（与 submit 口径一致），供前端刷新排队展示
                session_entries = sorted(
                    (e for e in self._waiting if e.session_id == entry.session_id),
                    key=lambda e: (e.priority, e.enqueued_at),
                )
                position = next(
                    (i for i, e in enumerate(session_entries, 1) if e.task_id == entry.task_id),
                    len(session_entries),
                )
                await self._event_bus.publish(
                    EventType.QUEUE_STATUS_UPDATE,
                    {
                        "action": "updated",
                        "task_id": task_id,
                        "position": position,
                        "description": new_description,
                    },
                )
                logger.info(
                    "排队任务已修改: task_id=%s, new_description=%.60s",
                    task_id,
                    new_description,
                )
                return True
        logger.warning("修改排队任务失败: task_id=%s 不在排队队列中", task_id)
        return False

    def get_queue_status(self) -> dict[str, Any]:
        """获取队列状态概览。"""
        return {
            "max_concurrent": self._max_concurrent,
            "running": len(self._running),
            "waiting": len(self._waiting),
            "available": self._available_slots,
            # 组级调度域当前占用（delegation 批次；空 dict 表示无 delegation 在跑）
            "groups": dict(self._group_running),
        }

    def get_waiting_tasks(self) -> list[QueueEntry]:
        """获取所有排队中的任务。"""
        return list(self._waiting)

    def get_running_tasks(self) -> list[QueueEntry]:
        """获取所有运行中的任务。"""
        return list(self._running.values())

    # -- 持久化 --

    async def _append_event(self, event: str, entry: QueueEntry) -> None:
        """向 queue.jsonl 追加事件记录；定时任务的终态另写一条执行记录。"""
        # 从任务元数据提取定时任务来源信息，供执行记录聚合
        source = None
        schedule_id = None
        channel_meta: dict[str, Any] = {}
        if entry.task is not None and entry.task.metadata:
            meta = entry.task.metadata
            if meta.get("source_type") == "scheduler":
                source = "scheduler"
            channel_meta = meta.get("channel_metadata") or {}
            schedule_id = channel_meta.get("schedule_id") or meta.get("schedule_id")
        now = datetime.now().isoformat()
        await self._storage.append_queue_event(
            {
                "event": event,
                "task_id": entry.task_id,
                "user_id": entry.user_id,
                "session_id": entry.session_id,
                "description": entry.description,
                "priority": entry.priority,
                "status": entry.status,
                # delegation 组级调度域：必须落盘，否则重启恢复后子任务又被会话
                # 门闩压成串行（docs/设计文档/执行层.md 调整四）
                "concurrency_group": entry.concurrency_group,
                "max_concurrent_in_group": entry.max_concurrent_in_group,
                # ts 供 _recover_from_journal 排序与 enqueued_at 恢复;
                # timestamp 保留兼容既有消费方
                "ts": now,
                "timestamp": now,
                "source": source,
                "schedule_id": schedule_id,
            }
        )
        if source == "scheduler" and event in _TERMINAL_EVENTS:
            # 执行记录是观测数据（schedule_runs/*.jsonl），写失败只告警，
            # 绝不能把调度主流程带崩
            try:
                await self._storage.record_schedule_run(
                    self._build_schedule_run(entry, event, channel_meta, now)
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "写入定时任务执行记录失败: task_id=%s, err=%s", entry.task_id, e
                )

    @staticmethod
    def _build_schedule_run(
        entry: QueueEntry, status: str, channel_meta: dict, finished_at: str
    ) -> dict:
        """构造一条定时任务执行记录（一行 = 一次运行）。

        ``triggered_at`` 取入队时间：定时任务入队即触发（priority=0 且不入会话
        门闩排队），故它既是触发时刻、也是耗时起点；恢复自 journal 的条目没有
        ``enqueued_at``，此时退回结束时间（耗时记 0 而非编造）。
        """
        meta = (entry.task.metadata if entry.task else None) or {}
        triggered_at = entry.enqueued_at or finished_at
        return {
            "schedule_id": channel_meta.get("schedule_id") or meta.get("schedule_id") or "",
            "schedule_name": channel_meta.get("schedule_name") or "",
            "task_type": channel_meta.get("task_type") or "",
            "task_id": entry.task_id,
            "status": status,
            "channel": meta.get("source") or "",
            "description": entry.description,
            "triggered_at": triggered_at,
            "finished_at": finished_at,
            "duration_ms": _elapsed_ms(triggered_at, finished_at),
        }
