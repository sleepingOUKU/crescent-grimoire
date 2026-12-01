"""SchedulerAgent — 定时任务调度器。

核心组件（非插件），支持两种任务类型：
  - recurring: 按 cron 表达式周期触发
  - once:      一次性任务，在指定时间触发后自动禁用

触发时发送 instruction（指导文本）给 LLM，由 LLM 自行决定是否使用 Skill。

构造 `ChannelMessage(message_type="scheduled_trigger")` 送入 SessionManager：内容是
**系统给 agent 的指令**，上下文层按 `metadata["trigger_type"]` 以 system 角色注入
（`ContextManager._build_user_input_message`），消息由 agent_loop 用人设生成，任务完成后
经 `ChannelService._on_task_completed` 回投到来源渠道（Web 走 WebSocket）——本类不再自行
调用 NotificationManager 推送（否则会额外推一条「任务已提交，开始执行」）。

设计文档: docs/设计文档/系统架构与数据流转.md §3
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from croniter import croniter

from crescent.utils.id_generator import generate_id


def _to_local_naive(time_str: str | None) -> datetime | None:
    """将 ISO 时间字符串转为本地 naive datetime（剥离时区信息）。"""
    if not time_str:
        return None
    try:
        dt = datetime.fromisoformat(time_str)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except (ValueError, TypeError):
        return None


from crescent.models.constants import GENERAL_WORKSPACE_ID  # noqa: E402
from crescent.models.message import ChannelMessage  # noqa: E402
from crescent.models.schedule import ScheduledTask  # noqa: E402
from crescent.routing.push_resolver import resolve_push_target  # noqa: E402

if TYPE_CHECKING:
    from crescent.routing.session_manager import SessionManager
    from crescent.storage.storage_manager import StorageManager

logger = logging.getLogger(__name__)


def _is_pinned_target(target_channel: str | None) -> bool:
    """target_channel 是否为「指定具体渠道」（非 auto/空）。"""
    return (target_channel or "").strip() not in ("", "auto")


class SchedulerAgent:
    """定时任务调度器。

    职责:
        1. 从配置加载定时任务列表
        2. 按任务类型调度触发（cron / 一次性）
        3. 构造 scheduled_trigger 指令送入 SessionManager（消息由 agent_loop 生成、任务回投）
        4. 支持运行时增删改定时任务

    调用链路:
        触发 → SchedulerAgent._on_trigger(task)
        → SessionManager.process_input(ChannelMessage(
            message_type="scheduled_trigger", content=instruction,
        ))
        → （system 指令 → agent_loop 生成消息 → 任务结果回投渠道）
    """

    def __init__(
        self,
        session_manager: SessionManager,
        storage_manager: StorageManager,
    ) -> None:
        self._session_manager = session_manager
        self._storage = storage_manager
        self._tasks: dict[str, ScheduledTask] = {}
        self._running: bool = False
        self._loop_task: asyncio.Task | None = None

    # ── 生命周期 ──────────────────────────────────────────────────

    async def start(self) -> None:
        """启动调度器: 加载定时任务 + 开始调度循环。"""
        await self._load_tasks()
        self._compute_all_next_run()
        self._running = True
        self._loop_task = asyncio.create_task(self._schedule_loop())
        logger.info("SchedulerAgent started with %d tasks", len(self._tasks))

    async def stop(self) -> None:
        """停止调度器: 取消调度循环。"""
        self._running = False
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        logger.info("SchedulerAgent stopped")

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def task_count(self) -> int:
        return len(self._tasks)

    # ── 调度循环 ──────────────────────────────────────────────────

    async def _schedule_loop(self) -> None:
        """调度主循环: 每 10 秒检查任务是否到期并触发。"""
        # per-task 执行锁，防止同一任务并发执行
        running_tasks: set[str] = set()
        while self._running:
            try:
                for task_id, task in list(self._tasks.items()):
                    if not task.enabled:
                        continue
                    if task_id in running_tasks:
                        continue  # 上一次还在执行中，跳过
                    if self._should_trigger(task):
                        running_tasks.add(task_id)

                        async def _run_and_unlock(t=task, tid=task_id):
                            try:
                                await self._on_trigger(t)
                            finally:
                                running_tasks.discard(tid)

                        asyncio.create_task(_run_and_unlock())
            except Exception as e:
                logger.error("Scheduler loop error: %s", e)
            await asyncio.sleep(10)

    async def _on_trigger(self, task: ScheduledTask) -> None:
        """任务触发: 构造 ChannelMessage 送入 SessionManager（消息由 agent_loop 生成并回投）。"""
        try:
            content = self._build_trigger_content(task)
            target, _, _ = await self._resolve_trigger_target(task)

            message = ChannelMessage(
                channel_type=target,
                user_id=task.user_id,
                session_id="",
                content=content,
                message_type="scheduled_trigger",
                workspace_id=GENERAL_WORKSPACE_ID,
                metadata={
                    "skill_name": task.skill_name,
                    "schedule_id": task.schedule_id,
                    "schedule_name": task.name,
                    "task_type": task.task_type,
                    # 指定渠道直推语义：任务完成回投时仍投该渠道，不被活跃渠道覆盖
                    "pinned_channel": _is_pinned_target(task.target_channel),
                },
            )
            await self._session_manager.process_input(message)

            # 更新触发统计
            await self._finalize_trigger(task)

            logger.info(
                "Triggered scheduled task: %s (%s) type=%s",
                task.name,
                task.schedule_id,
                task.task_type,
            )

        except Exception as e:
            await self._handle_trigger_failure(task, e)

    @staticmethod
    def _build_trigger_content(task: ScheduledTask) -> str:
        """触发内容：使用 instruction，若无则回退到旧格式；带技能时附加建议。"""
        content = task.instruction if task.instruction else f"[定时触发] {task.name}"
        if task.skill_name:
            content = f"[定时触发: {task.name}]\n建议使用技能: {task.skill_name}\n\n{content}"
        return content

    async def _resolve_trigger_target(
        self, task: ScheduledTask
    ) -> tuple[str, str | None, str | None]:
        """解析推送目标，返回 (渠道, 账号 ID, 平台发送者 ID)。

        - target_channel 为 auto/空 → 自动选择，按用户最近活跃渠道解析
          （Presence 活跃链：当前活跃端 → 偏好渠道 → 最近活跃渠道）
        - 指定具体渠道 → 直推该渠道，不受活跃状态覆盖
        """
        presence = await self._storage.get_presence(task.user_id)
        if not _is_pinned_target(task.target_channel):
            channel, account_id, platform_sender_id = resolve_push_target(presence)
        else:
            channel, account_id, platform_sender_id = resolve_push_target(
                presence,
                configured_target=(task.target_channel or "").strip(),
                force_configured=True,
            )
        return channel or "web", account_id, platform_sender_id

    async def _finalize_trigger(self, task: ScheduledTask) -> None:
        """更新触发统计，按 task_type / max_runs 决定是否自动禁用，最后落盘。"""
        now_iso = datetime.now().isoformat()
        task.last_run = now_iso
        task.trigger_count += 1
        task.last_error = None

        # 单次任务: 触发后自动禁用
        if task.task_type == "once":
            task.enabled = False
            task.next_run = None
            logger.info("One-time task '%s' auto-disabled after trigger", task.name)
        elif task.max_runs > 0 and task.trigger_count >= task.max_runs:
            # 达到 max_runs 上限: 自动禁用，避免"已耗尽却仍显示启用且永不触发"
            task.enabled = False
            task.next_run = None
            logger.info(
                "Scheduled task '%s' reached max_runs=%d, auto-disabled",
                task.name,
                task.max_runs,
            )
        else:
            task.next_run = self._compute_next_run_for_task(task)

        await self._save_task(task)

    async def _handle_trigger_failure(self, task: ScheduledTask, e: Exception) -> None:
        """失败路径：记录错误并推进 last_run，避免每个 10s tick 重复触发。"""
        task.last_error = str(e)
        task.trigger_count += 1
        # 失败也更新 last_run：否则 _should_trigger_cron/_should_trigger_time
        # 会在每个 10s tick 重复触发（原为无限重试循环）
        now_iso = datetime.now().isoformat()
        task.last_run = now_iso
        if task.task_type == "once":
            # 一次性任务失败后与成功路径一致地禁用，避免永久悬挂
            task.enabled = False
            task.next_run = None
        else:
            task.next_run = self._compute_next_run_for_task(task)
        await self._save_task(task)
        logger.error("Failed to trigger task %s: %s", task.schedule_id, e)

    def _should_trigger(self, task: ScheduledTask) -> bool:
        """检查任务是否应该在当前分钟内触发。

        根据 task_type 采用不同的判断逻辑：
        - recurring: cron 表达式匹配
        - once:      run_at 时间到达
        """
        if task.task_type == "recurring":
            return self._should_trigger_cron(task)
        elif task.task_type == "once":
            return self._should_trigger_time(task)
        return False

    def _should_trigger_cron(self, task: ScheduledTask) -> bool:
        """cron 表达式触发判断。"""
        if not task.cron_expression:
            return False
        now = datetime.now()
        try:
            cron = croniter(task.cron_expression, now)
            prev = cron.get_prev(datetime)
            if prev.tzinfo is not None:
                prev = prev.astimezone().replace(tzinfo=None)
            diff = (now - prev).total_seconds()
            if diff < 60:
                if task.last_run:
                    last = _to_local_naive(task.last_run)
                    if last and (now - last).total_seconds() < 60:
                        return False
                # 检查 max_runs 限制
                if task.max_runs > 0 and task.trigger_count >= task.max_runs:
                    return False
                return True
            return False
        except (ValueError, KeyError) as e:
            # 非法 cron ⇒ 该任务永不触发（静默失效）。按「任务:字段」只警告一次，
            # 避免调度循环每个 tick 刷屏。
            self._warn_invalid_schedule_once(task.schedule_id, "cron", e, "cron 表达式")
            return False

    def _should_trigger_time(self, task: ScheduledTask) -> bool:
        """指定时间触发判断（once）。"""
        if not task.run_at:
            return False
        now = datetime.now()
        try:
            run_at = _to_local_naive(task.run_at)
            if run_at is None:
                return False

            # 判断当前时间是否已经到达 run_at
            diff = (now - run_at).total_seconds()
            if diff < 0:
                return False  # 还没到时间

            # once: 只触发一次
            if task.last_run:
                return False  # 已经触发过
            # 在 run_at 之后且未触发过 → 触发
            return True

        except (ValueError, TypeError) as e:
            # 非法 run_at ⇒ 该任务永不触发（静默失效）。同上，只警告一次。
            self._warn_invalid_schedule_once(task.schedule_id, "run_at", e, "run_at 时间")
            return False

    def _warn_invalid_schedule_once(self, schedule_id: str, field: str, err: Exception, label: str) -> None:
        """非法调度字段的告警去重：同一任务同一字段只警告一次。"""
        warned = getattr(self, "_invalid_schedule_warned", None)
        if warned is None:
            warned = set()
            self._invalid_schedule_warned = warned
        key = f"{schedule_id}:{field}"
        if key in warned:
            return
        warned.add(key)
        logger.warning(
            "定时任务 %s 的 %s 非法: %s（该任务不会被触发，请修正后重新保存）",
            schedule_id,
            label,
            err,
        )

    # ── 任务管理（CRUD） ─────────────────────────────────────────

    async def add_task(self, task: ScheduledTask) -> ScheduledTask:
        """添加定时任务。如果 schedule_id 为空则自动生成。"""
        if not task.schedule_id:
            task.schedule_id = generate_id()
        if not task.next_run:
            task.next_run = self._compute_next_run_for_task(task)
        self._tasks[task.schedule_id] = task
        await self._save_task(task)
        return task

    async def remove_task(self, task_id: str) -> bool:
        """删除定时任务，返回是否成功。"""
        removed = self._tasks.pop(task_id, None)
        if removed is None:
            return False
        try:
            await self._storage.delete_scheduled_task(task_id)
        except Exception as e:
            logger.warning("Failed to delete scheduled task %s: %s", task_id, e)
        return True

    async def update_task(self, task_id: str, updates: dict[str, Any]) -> ScheduledTask | None:
        """更新定时任务，返回更新后的任务。不存在的任务返回 None。"""
        task = self._tasks.get(task_id)
        if task is None:
            return None
        for key, value in updates.items():
            if hasattr(task, key) and key != "schedule_id":
                setattr(task, key, value)
        # 重新计算 next_run
        task.next_run = self._compute_next_run_for_task(task)
        await self._save_task(task)
        return task

    def get_task(self, task_id: str) -> ScheduledTask | None:
        """获取指定定时任务。"""
        return self._tasks.get(task_id)

    def list_tasks(self) -> list[ScheduledTask]:
        """列出所有定时任务。"""
        return list(self._tasks.values())

    async def toggle_task(self, task_id: str) -> ScheduledTask | None:
        """切换定时任务的启用/禁用状态。"""
        task = self._tasks.get(task_id)
        if task is None:
            return None
        task.enabled = not task.enabled
        if task.enabled:
            task.next_run = self._compute_next_run_for_task(task)
        await self._save_task(task)
        return task

    async def trigger_now(self, task_id: str) -> bool:
        """立即触发一次（不等待到期）。"""
        task = self._tasks.get(task_id)
        if task is None:
            return False
        asyncio.create_task(self._on_trigger(task))
        return True

    # ── 辅助方法 ──────────────────────────────────────────────────

    @staticmethod
    def _compute_next_run(cron_expression: str) -> str | None:
        """根据 cron 表达式计算下次触发时间（本地时间）。"""
        if not cron_expression:
            return None
        try:
            now = datetime.now()
            cron = croniter(cron_expression, now)
            next_dt = cron.get_next(datetime)
            if next_dt.tzinfo is not None:
                next_dt = next_dt.astimezone().replace(tzinfo=None)
            return next_dt.isoformat()
        except (ValueError, KeyError):
            return None

    @staticmethod
    def _compute_next_n_runs(cron_expression: str, n: int = 5) -> list[str]:
        """根据 cron 表达式计算未来 N 次触发时间（本地时间）。

        Args:
            cron_expression: cron 表达式
            n: 需要计算的次数，默认 5

        Returns:
            ISO 8601 格式的时间字符串列表
        """
        if not cron_expression:
            return []
        try:
            now = datetime.now()
            cron = croniter(cron_expression, now)
            runs = []
            for _ in range(n):
                next_dt = cron.get_next(datetime)
                if next_dt.tzinfo is not None:
                    next_dt = next_dt.astimezone().replace(tzinfo=None)
                runs.append(next_dt.isoformat())
            return runs
        except (ValueError, KeyError):
            return []

    def _compute_next_run_for_task(self, task: ScheduledTask) -> str | None:
        """根据任务类型计算下次触发时间。"""
        if task.task_type == "recurring":
            return self._compute_next_run(task.cron_expression)
        elif task.task_type == "once":
            return task.run_at
        return None

    def _compute_all_next_run(self) -> None:
        """为所有启用任务计算 next_run。"""
        for task in self._tasks.values():
            if task.enabled and not task.next_run:
                task.next_run = self._compute_next_run_for_task(task)

    # ── 持久化 ────────────────────────────────────────────────────

    async def _load_tasks(self) -> None:
        """从存储加载定时任务列表，并自动迁移旧的 specific_time 类型。"""
        try:
            tasks = await self._storage.get_scheduled_tasks("")
            if tasks:
                migrated = False
                for task in tasks:
                    # 自动迁移：specific_time → recurring + cron
                    if task.task_type == "specific_time":
                        task.task_type = "recurring"
                        if task.run_at:
                            try:
                                dt = datetime.fromisoformat(task.run_at)
                                task.cron_expression = f"{dt.minute} {dt.hour} * * *"
                            except (ValueError, TypeError):
                                task.cron_expression = "0 0 * * *"
                        task.next_run = None
                        migrated = True
                        logger.info(
                            "Migrated specific_time task '%s' → recurring (cron: %s)",
                            task.name,
                            task.cron_expression,
                        )
                    self._tasks[task.schedule_id] = task
                if migrated:
                    # 保存迁移后的任务
                    for task in self._tasks.values():
                        await self._save_task(task)
                logger.info("Loaded %d scheduled tasks", len(tasks))
        except Exception as e:
            logger.debug("Failed to load scheduled tasks: %s", e)

    async def _save_task(self, task: ScheduledTask) -> None:
        """持久化定时任务。"""
        try:
            await self._storage.save_scheduled_task(task)
        except Exception as e:
            logger.warning("Failed to save scheduled task %s: %s", task.schedule_id, e)
