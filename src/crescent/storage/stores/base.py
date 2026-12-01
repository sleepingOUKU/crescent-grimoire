"""StoreBaseMixin — 领域 Store 共享的基础设施。

提供相对路径解析与 per-path 锁访问，供各领域 Mixin 使用。
依赖 ``self._state`` / ``self._append`` / ``self._meta`` / ``self._base_dir`` /
``self._path_lock_registry``（由 StorageManager.__init__ 初始化）。

``_meta`` 是元数据（workspace / session / task）的权威源（SQLite），
``_state`` / ``_append`` 只承载非元数据的文件与 JSONL。
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any


class StoreBaseMixin:
    """共享基础设施：路径解析 + 路径锁。"""

    def _full_path(self, rel_path: str) -> Path:
        """相对路径 → base_dir 下的绝对路径。"""
        return Path(self._base_dir) / rel_path

    def full_path(self, rel_path: str) -> Path:
        """公开：相对路径 → base_dir 下的绝对路径（F 轮公开访问器）。"""
        return Path(self._base_dir) / rel_path

    async def read_state(self, path: str) -> dict | list | None:
        """公开：读取 state 文件（替代外部直触 ``_state.read``）。"""
        return await self._state.read(path)

    async def write_state(self, path: str, data: dict | list) -> None:
        """公开：写入 state 文件（替代外部直触 ``_state.write``）。"""
        await self._state.write(path, data)

    def _path_lock(self, path: str) -> asyncio.Lock:
        """返回路径对应的 asyncio.Lock（供 async with 使用）。"""
        return self._path_lock_registry.get_lock(path)

    async def _with_path_lock(self, path: str, fn) -> Any:
        """在 per-path 锁内执行 RMW 回调（统一并发控制入口）。"""
        lock = self._path_lock_registry.get_lock(path)
        async with lock:
            return await fn()

    async def write_with_lock(self, path: str, mutate) -> Any:
        """在 per-path 锁内执行 read-modify-write（RMW 专用糖）。

        锁覆盖 read → mutate → write 整个区间；仅给 write 加锁防不住
        「后写覆盖先写」的丢更新（读写在锁外时）。

        Args:
            path:   相对路径（作为锁 key，与 AppendStore 共用同一注册表）。
            mutate: 接收当前数据（不存在时传 None），返回待写入的新数据；
                    返回 None 表示不写。支持同步或异步回调。

        Returns:
            mutate 的返回值。
        """
        lock = self._path_lock_registry.get_lock(path)
        async with lock:
            current = await self._state.read(path)
            updated = mutate(current)
            if inspect.isawaitable(updated):
                updated = await updated
            if updated is not None:
                await self._state.write(path, updated)
            return updated
