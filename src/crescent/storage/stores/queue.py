"""QueueMixin — 任务队列事件持久化。"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class QueueMixin:
    """队列事件：queue.jsonl 的追加 / 读取 / 归档。"""

    @staticmethod
    def _queue_path() -> str:
        return "queue.jsonl"

    async def append_queue_event(self, event: dict) -> None:
        """追加队列事件到 queue.jsonl（O(1) 追加）。"""
        await self._append.append(self._queue_path(), event)

    async def get_queue_events(self) -> list[dict]:
        """读取所有队列事件。"""
        return await self._append.read_all(self._queue_path())

    async def archive_queue(self) -> None:
        """归档队列事件（清除已完成任务的事件）。"""
        logger.debug("开始归档队列事件")
        events = await self.get_queue_events()
        completed_ids = {e["task_id"] for e in events if e.get("event") == "completed"}
        remaining = [e for e in events if e.get("task_id") not in completed_ids]
        # 全量重写 JSONL 仅保留未完成事件（逻辑过滤，非物理截断）
        await self._append.rewrite(self._queue_path(), remaining)
        logger.info(
            "队列归档完成: events=%d, completed=%d, remaining=%d",
            len(events),
            len(completed_ids),
            len(remaining),
        )
