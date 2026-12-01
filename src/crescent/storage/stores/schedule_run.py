"""ScheduleRunMixin — 定时任务执行记录（JSONL，一行 = 一次运行）。

为什么是独立 JSONL 而不是 SQLite 表 / ``queue.jsonl``（2026-10-13 定案）：

- ``data/queue.jsonl`` 是任务队列的**恢复 journal**（重启据此重建队列），且
  ``archive_queue`` 每 6 小时清掉已完成任务的事件 —— 拿它当历史，记录会归零；
- 执行记录只写不改、只按时间倒序翻，正是「一行一次运行」的追加日志形态，
  不需要建表（xxl-job 式：平时不看，要看时从后往前走）；
- 按天一个文件（``schedule_runs/YYYY-MM-DD.jsonl``）让「保留 N 天」退化成
  「删过期文件」，单个文件也保持小到可以整读。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

#: 执行记录目录（相对 base_dir），按天一个文件
_RUN_DIR = "schedule_runs"
#: 保留天数：超期文件在每天首次写入时清理
_RUN_RETENTION_DAYS = 30
#: 单页上限（防止 limit 被前端传成天文数字把 30 个文件全读进来）
_RUN_MAX_LIMIT = 200


class ScheduleRunMixin:
    """执行记录：只追加 + 按天翻滚 + 保留 N 天 + 按时间倒序游标分页。"""

    #: 上次执行过期清理的日期（类属性兜底，见 ScheduleMixin 的同名说明）
    _schedule_run_cleaned_day: str = ""

    @staticmethod
    def _schedule_run_path(day: str) -> str:
        """当天记录文件路径（相对 base_dir）。"""
        return f"{_RUN_DIR}/{day}.jsonl"

    async def record_schedule_run(self, record: dict) -> None:
        """追加一条运行记录（落在 ``finished_at`` 当天，一次运行一行）。"""
        finished_at = str(record.get("finished_at") or "")
        day = finished_at[:10] or datetime.now().date().isoformat()
        await self._append.append(self._schedule_run_path(day), record)
        await self._cleanup_schedule_runs(day)

    async def get_schedule_runs(
        self, limit: int = 20, before: str = "", schedule_id: str = ""
    ) -> list[dict]:
        """按时间倒序读取运行记录（游标分页）。

        Args:
            limit: 本页条数（1..200，默认 20）。
            before: 游标 —— 只返回 ``finished_at`` 严格早于它的记录（取上一页
                最后一条的 ``finished_at`` 即可翻下一页）。
            schedule_id: 只看某个任务的记录（非空时过滤）。

        Returns:
            倒序（最新在前）的运行记录列表。
        """
        try:
            limit = max(1, min(int(limit), _RUN_MAX_LIMIT))
        except (TypeError, ValueError):
            limit = 20

        runs: list[dict] = []
        for day in self._schedule_run_days():
            records = await self._append.read_all(self._schedule_run_path(day))
            for record in reversed(records):
                if before and str(record.get("finished_at") or "") >= before:
                    continue
                if schedule_id and record.get("schedule_id") != schedule_id:
                    continue
                runs.append(record)
                if len(runs) >= limit:
                    return runs
        return runs

    @staticmethod
    def _schedule_run_days() -> list[str]:
        """候选文件名（今天 → 保留期最早一天，倒序）。

        不列目录：保留期决定了可能存在的文件集合，直接按日期拼路径即可，且对
        内存 Store（测试）同样成立。多取一天（``+1``）是为了与清理口径对齐 ——
        ``_cleanup_schedule_runs`` 只删严格早于「今天 - 保留天数」的文件，恰好
        保留期最早那天的文件仍在盘上，也该能被读到。
        """
        today = datetime.now().date()
        return [
            (today - timedelta(days=offset)).isoformat()
            for offset in range(_RUN_RETENTION_DAYS + 1)
        ]

    async def _cleanup_schedule_runs(self, day: str) -> None:
        """删除保留期外的记录文件（每天首次写入时执行一次）。"""
        if self._schedule_run_cleaned_day == day:
            return
        self._schedule_run_cleaned_day = day
        if self._is_memory_dir():
            return
        directory = Path(self._base_dir) / _RUN_DIR
        cutoff = datetime.now().date() - timedelta(days=_RUN_RETENTION_DAYS)
        try:
            files = await asyncio.to_thread(lambda: list(directory.glob("*.jsonl")))
        except OSError:  # pragma: no cover - 目录不可读时不影响写入
            return
        removed = 0
        for fp in files:
            try:
                file_day = date.fromisoformat(fp.stem)
            except ValueError:
                continue
            if file_day >= cutoff:
                continue
            try:
                await asyncio.to_thread(fp.unlink)
                removed += 1
            except OSError:  # pragma: no cover
                continue
        if removed:
            logger.info("清理过期执行记录: removed=%d, cutoff=%s", removed, cutoff.isoformat())
