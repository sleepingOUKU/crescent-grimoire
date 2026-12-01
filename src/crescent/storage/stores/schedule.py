"""ScheduleMixin — 定时任务持久化（MetaDB ``schedule`` 表）。"""

from __future__ import annotations

import logging
from dataclasses import asdict

from crescent.models.schedule import ScheduledTask

logger = logging.getLogger(__name__)


class ScheduleMixin:
    """定时任务：``schedule`` 表读写（旧 ``schedules.json`` 读时迁移）。

    迁移背景见 docs/审查与方案/存储选型评估.md：定时任务是要按用户查询、
    要 UPSERT 的元数据，放 SQLite 比 JSON 整文件 RMW 更合适；旧文件在首次
    访问时导入一次后删除（沿用 ``SessionMixin._migrate_legacy_fold_records``
    的读时迁移先例，不另写一次性脚本）。
    """

    #: 旧形态路径（顶层 ``{"schedules": [...]}``），迁移完成后删除
    _LEGACY_SCHEDULES_PATH = "schedules.json"
    #: 本进程是否已做过迁移检查（类属性兜底：StorageManager.__init__ 不调
    #: 各 Mixin 的 __init__，故不能用实例初始化）
    _legacy_schedules_checked: bool = False

    async def get_scheduled_tasks(self, user_id: str) -> list[ScheduledTask]:
        """读取定时任务列表。

        user_id 为空时返回全部任务，非空时按 user_id 过滤。
        """
        await self._migrate_legacy_schedules()
        rows = await self._meta.list_scheduled_tasks(user_id)
        return [ScheduledTask(**row) for row in rows]

    async def save_scheduled_task(self, task: ScheduledTask) -> None:
        """保存定时任务（按 schedule_id UPSERT）。"""
        logger.debug("保存定时任务: schedule_id=%s, user_id=%s", task.schedule_id, task.user_id)
        # 先迁移再写：否则「先建新任务、后加载列表」时旧文件会被判定为过时而漏掉
        await self._migrate_legacy_schedules()
        await self._meta.upsert_scheduled_task(asdict(task))

    async def delete_scheduled_task(self, schedule_id: str) -> None:
        """删除定时任务。"""
        logger.debug("删除定时任务: schedule_id=%s", schedule_id)
        # 同理：删除后若旧文件仍在，下次启动会把已删任务导回来
        await self._migrate_legacy_schedules()
        await self._meta.delete_scheduled_task(schedule_id)

    async def _migrate_legacy_schedules(self) -> None:
        """把旧 ``schedules.json`` 一次性导入 ``schedule`` 表，然后删除旧文件。

        只在表为空时导入：表已有行说明数据已经在新位置，旧文件不再可信
        （避免用户删掉的任务被旧文件「复活」）。
        """
        if self._legacy_schedules_checked:
            return
        self._legacy_schedules_checked = True
        if await self._meta.count_scheduled_tasks():
            return
        data = await self._state.read(self._LEGACY_SCHEDULES_PATH)
        if not isinstance(data, dict):
            return
        records = [s for s in (data.get("schedules") or []) if isinstance(s, dict)]
        for record in records:
            await self._meta.upsert_scheduled_task(record)
        await self._state.delete(self._LEGACY_SCHEDULES_PATH)
        if records:
            logger.info("已将旧 schedules.json 迁移到 schedule 表: tasks=%d", len(records))
        else:
            logger.debug("旧 schedules.json 为空，已删除: path=%s", self._LEGACY_SCHEDULES_PATH)
