"""PathLockRegistry — 按规范化路径提供进程内 asyncio 互斥锁。

用途：统一存储层的 read-modify-write 并发控制。

- 同一路径（含跨 Store/类）共享同一把 asyncio.Lock，避免"半套锁"：
  部分 RMW 加锁、部分不加锁导致的并发丢字段/竞态。
- 路径经 os.path.normpath 规范化，Windows/Unix 斜杠差异被归一。
- 进程内有效（单进程 asyncio 架构）；跨进程写盘仍依赖文件级锁
  （utils/file_lock.py 的 flock/msvcrt），两者职责不同：
  asyncio.Lock 串行化协程级 read-modify-write，文件锁串行化跨进程字节写。
"""

from __future__ import annotations

import asyncio
import os

__all__ = ["PathLockRegistry", "get_path_lock_registry", "reset_path_lock_registry"]


class PathLockRegistry:
    """路径 → asyncio.Lock 注册表。

    asyncio.Lock 的创建不依赖运行中的事件循环（惰性绑定 loop），
    而 dict.setdefault 在 CPython 下受 GIL 保护是原子的，
    因此 ``get_lock`` 可在同步或异步、单线程或多线程上下文安全调用。
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    def get_lock(self, path: str) -> asyncio.Lock:
        """返回路径对应的 asyncio.Lock（不存在则创建）。

        Args:
            path: 相对或绝对路径（可带 / 或 \\ 分隔）。
        """
        key = os.path.normpath(path)
        return self._locks.setdefault(key, asyncio.Lock())

    def __len__(self) -> int:
        return len(self._locks)

    def clear(self) -> None:
        """清空全部锁（测试隔离用）。"""
        self._locks.clear()


# 全局单例：进程内所有存储组件共享，确保同一路径跨类互斥
_shared_registry: PathLockRegistry | None = None


def get_path_lock_registry() -> PathLockRegistry:
    """返回全局共享的 PathLockRegistry 单例。"""
    global _shared_registry
    if _shared_registry is None:
        _shared_registry = PathLockRegistry()
    return _shared_registry


def reset_path_lock_registry() -> None:
    """重置全局单例（测试用）。"""
    global _shared_registry
    _shared_registry = None
