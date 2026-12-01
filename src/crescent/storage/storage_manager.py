"""Storage manager — 组合各领域 Store Mixin 的存储门面。

拆分（docs/审查与方案/未实现项重构方案.md E1）：具体实现按领域分布于 storage/stores/ 各 Mixin，
本类通过多继承组合它们并保留全部对外方法签名（外部调用零改动）。

领域 Mixin 依赖的共享基础设施（``_state`` / ``_append`` / ``_meta`` /
``_base_dir`` / ``_path_lock_registry``）在本类的 __init__ 中初始化。

目录结构:
  data/crescent.db              ← 元数据权威源（workspace / session / task / schedule 四表）
  data/users/{user_id}/
  data/workspaces/{workspace_id}/workspace_context.json
  data/workspaces/{workspace_id}/tasks/{task_id}/task_loop.jsonl
  data/sessions/{session_id}/session_messages.jsonl
  data/queue.jsonl
  data/schedule_runs/YYYY-MM-DD.jsonl   ← 定时任务执行记录（一行 = 一次运行，保留 30 天）

元数据（workspace / session / task / schedule）已由 ``MetaDB``
承载，聚合查询不再需要遍历目录树；其余追加型数据（消息、loop 事件、blob、
图片、折叠记录、执行记录）仍是文件/JSONL，见 docs/审查与方案/存储选型评估.md。
"""

from __future__ import annotations

from pathlib import Path

from crescent.storage.stores import (
    GenericMixin,
    MemoryMixin,
    QueueMixin,
    ScheduleMixin,
    ScheduleRunMixin,
    SessionMixin,
    StoreBaseMixin,
    TaskMixin,
    WorkspaceMixin,
)


class StorageManager(
    StoreBaseMixin,
    GenericMixin,
    MemoryMixin,
    WorkspaceMixin,
    SessionMixin,
    TaskMixin,
    ScheduleMixin,
    ScheduleRunMixin,
    QueueMixin,
):
    """存储管理器 — 组合 StateStore + AppendStore，提供面向业务的高层接口。

    对外暴露的方法全部继承自各领域 Store Mixin（见 storage/stores/），
    包括：工作区、会话、任务、记忆、日程、队列、通用状态等。
    """

    def __init__(
        self,
        state_store: object | None = None,
        append_store: object | None = None,
        base_dir: str | Path | None = None,
        meta_store: object | None = None,
    ) -> None:
        """目录与底层 Store 均可缺省。

        全部缺省时自动装配「数据根目录（跟随 CRESCENT_DATA_DIR）+ 文件 Store +
        元数据库」，使调用方无需自行解析数据目录；显式传入时保持原有语义（含
        内存 Store 的 ``base_dir`` 命名空间用法，如 ``"mem://test"``）。

        Args:
            meta_store: 元数据权威源（``MetaDB``）。缺省时按数据源自动选择：
                内存 StateStore 或 ``mem://`` 命名空间的 ``base_dir`` 用进程内
                数据库（``":memory:"``），否则落到 ``<base_dir>/crescent.db``。
        """
        from crescent.core.paths import data_path
        from crescent.storage.file_stores import FileAppendStore, FileStateStore

        if base_dir is None:
            base_dir = str(data_path())
        if state_store is None:
            state_store = FileStateStore(base_dir)
        if append_store is None:
            append_store = FileAppendStore(base_dir)

        self._state = state_store
        self._append = append_store
        self._base_dir: str = str(base_dir)
        self._meta = meta_store if meta_store is not None else self._create_meta_db()
        # 共享 per-path asyncio 锁注册表：统一 read-modify-write 并发控制
        from crescent.utils.path_lock import get_path_lock_registry

        self._path_lock_registry = get_path_lock_registry()

    def _is_memory_dir(self) -> bool:
        """``base_dir`` 是否只是内存命名空间（``mem://...``）。

        这类值不是真实路径，任何 ``mkdir`` / 文件写入都必须跳过，否则会在
        仓库里创建出 ``mem:/`` 这样的字面目录（同 ``tests/test_debug_messages.py``
        曾经踩过的 Windows 路径坑）。
        """
        from crescent.storage.in_memory_stores import InMemoryStateStore

        return isinstance(self._state, InMemoryStateStore) or self._base_dir.startswith("mem://")

    def _create_meta_db(self) -> object:
        """按数据源选择元数据库落点。

        内存 Store（测试常以 ``base_dir="mem://test"`` 构造）不能拼真实路径，
        否则会意外在仓库里创建 ``mem:/crescent.db``。
        """
        from crescent.storage.meta_db import MetaDB

        if self._is_memory_dir():
            return MetaDB(":memory:")
        return MetaDB(Path(self._base_dir) / "crescent.db")

    def close(self) -> None:
        """关闭元数据库连接（幂等）。"""
        close = getattr(self._meta, "close", None)
        if close is not None:
            close()
