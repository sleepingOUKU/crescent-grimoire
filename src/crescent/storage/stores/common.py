"""GenericMixin — 通用状态 / Presence / 归档清理 / 存储统计。"""

from __future__ import annotations

import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class GenericMixin:
    """跨领域的通用存储操作。"""

    # ── 通用状态存取（namespace/key 约定） ─────────────────────

    async def get_state(self, namespace: str, key: str) -> dict | None:
        """读取通用状态文件。路径约定: {namespace}/{key}.json"""
        path = f"{namespace}/{key}.json"
        return await self._state.read(path)

    async def save_state(self, namespace: str, key: str, data: dict) -> None:
        """写入通用状态文件。路径约定: {namespace}/{key}.json"""
        path = f"{namespace}/{key}.json"
        await self._state.write(path, data)

    # ── Presence（用户当前活跃渠道） ───────────────────────────

    @staticmethod
    def _presence_path(user_id: str) -> str:
        return f"users/{user_id}/presence.json"

    async def get_presence(self, user_id: str) -> dict | None:
        """读取用户 Presence（当前活跃渠道/账号/各渠道最近活跃时间）。

        不存在时返回 None。
        """
        return await self._state.read(self._presence_path(user_id))

    async def update_presence(self, user_id: str, updates: dict) -> None:
        """更新用户 Presence（read-modify-write，带锁保护）。

        Args:
            user_id: 用户 ID。
            updates: 要合并写入的字段（如 current_channel / last_seen_at /
                     current_account_id / channel_last_seen）。
        """
        path = self._presence_path(user_id)
        lock = self._path_lock_registry.get_lock(path)
        async with lock:
            existing = await self._state.read(path) or {}
            existing.update(updates)
            await self._state.write(path, existing)

    # ── Archive & Cleanup ─────────────────────────────────────────

    async def cleanup_old_archives(self, retention_days: int) -> list[str]:
        """清理超过 retention_days 的 .bak 归档文件及残留 .tmp 临时文件。"""
        cutoff = time.time() - retention_days * 86400
        removed: list[str] = []
        base = Path(self._base_dir)
        for pattern in ("*.bak", "*.tmp"):
            for stale_file in base.rglob(pattern):
                try:
                    if stale_file.stat().st_mtime < cutoff:
                        removed.append(str(stale_file))
                        stale_file.unlink()
                except OSError:
                    continue
        return removed

    async def get_storage_stats(self) -> dict:
        """计算存储统计信息。"""
        base = Path(self._base_dir)
        stats: dict = {
            "total_files": 0,
            "total_size_bytes": 0,
            "json_files": 0,
            "jsonl_files": 0,
            "archive_files": 0,
        }
        if not base.is_dir():
            return stats
        for f in base.rglob("*"):
            if f.is_file():
                stats["total_files"] += 1
                stats["total_size_bytes"] += f.stat().st_size
                if f.suffix == ".json":
                    stats["json_files"] += 1
                elif f.suffix == ".jsonl":
                    stats["jsonl_files"] += 1
                elif f.suffix == ".bak":
                    stats["archive_files"] += 1
        return stats

    async def list_user_ids(self) -> list[str]:
        """公开：列出 users/ 目录下的所有用户 ID（供定期记忆合并等遍历）。"""
        users_dir = Path(self._base_dir) / "users"
        if not users_dir.is_dir():
            return []
        return sorted(d.name for d in users_dir.iterdir() if d.is_dir())
