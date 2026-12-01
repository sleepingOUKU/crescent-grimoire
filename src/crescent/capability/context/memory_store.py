"""MemoryStore — 记忆条目的内存缓存。

缓存 ``data/crescent.db`` 的 ``memory`` 表解析结果（active 子集），避免每次访问
都查库。记忆条目写入或后台结算完成时失效缓存。

支持版本追踪：每次记忆变更时 version 递增，
ContextManager 可检测版本变化以注入增量记忆。

设计文档: docs/设计文档/能力层_上下文与记忆.md §3.5、
docs/审查与方案/记忆类型定义与生命周期改造方案.md §9
"""

from __future__ import annotations

import logging
from typing import Any

from crescent.capability.memory.ranking import effective_weight
from crescent.models.memory import MemoryEntry, memory_is_active, memory_is_archived

logger = logging.getLogger(__name__)


class MemoryStore:
    """记忆条目的内存缓存（支持版本追踪）。

    在 CrescentApp 初始化时创建，注入到 ContextManager 和 MemoryExtractor。

    职责:
        - 缓存 memory 表的活跃条目（按 user / workspace 维度）
        - 提供按 user_id / workspace_id 维度的记忆读取
        - 写入新记忆条目时自动失效缓存
        - 版本追踪：每次变更时 version 递增，支持增量记忆检测
    """

    def __init__(self, storage_manager=None) -> None:
        self._cache: dict[str, list[dict]] = {}  # key: "{user_id}" or "{user_id}:{workspace_id}"
        self._storage = storage_manager
        # 版本追踪：每次记忆变更时递增
        self._version: int = 0
        self._last_modified: str = ""  # ISO 格式时间戳

    # -- 读取 --

    def get_user_memories(self, user_id: str) -> list[MemoryEntry]:
        """获取指定用户的活跃记忆条目列表（已排序）。"""
        entries = self._cache.get(user_id)
        if entries is None:
            return []
        return self._sort_entries([self._dict_to_entry(e) for e in entries if memory_is_active(e)])

    def get_workspace_memories(self, user_id: str, workspace_id: str) -> list[MemoryEntry]:
        """获取指定工作空间的活跃记忆条目列表。"""
        key = f"{user_id}:{workspace_id}"
        entries = self._cache.get(key)
        if entries is None:
            return []
        return self._sort_entries([self._dict_to_entry(e) for e in entries if memory_is_active(e)])

    def get_archived_user_memories(self, user_id: str) -> list[MemoryEntry]:
        """获取指定用户的归档条目（命中即复活用；归档层不参与常规召回）。"""
        return self._archived(self._cache.get(user_id))

    def get_archived_workspace_memories(
        self, user_id: str, workspace_id: str
    ) -> list[MemoryEntry]:
        """获取指定工作空间的归档条目（命中即复活用）。"""
        return self._archived(self._cache.get(f"{user_id}:{workspace_id}"))

    # -- 写入 --

    def add_memory(self, entry: MemoryEntry) -> None:
        """添加新记忆条目并失效缓存。"""
        # 直接失效全部缓存（简单可靠）
        self.invalidate()
        self._bump_version()

    def update_memory(self, entry_id: str, updates: dict[str, Any]) -> None:
        """更新已有记忆条目。"""
        for cache_key, entries in self._cache.items():
            for entry_dict in entries:
                if entry_dict.get("key") == entry_id:
                    entry_dict.update(updates)
                    self.invalidate(cache_key)
                    self._bump_version()
                    return

    # -- 缓存管理 --

    def invalidate(self, cache_key: str | None = None) -> None:
        """失效指定缓存或全部缓存。"""
        if cache_key is None:
            self._cache.clear()
        else:
            self._cache.pop(cache_key, None)

    def mark_modified(self) -> None:
        """公开：标记记忆已变更（bump version，供增量记忆检测）。

        由实际写入路径在写入完成后调用。
        """
        self._bump_version()

    def apply_round(self, cache_key: str, hit_keys: list[str]) -> None:
        """同步一轮记账到内存缓存：全部条目 +1 轮曝光，命中条目 +1 命中。

        `cache_key` 与缓存键一致：用户池是 `user_id`，工作区池是 `user_id:workspace_id`。
        """
        from datetime import datetime

        entries = self._cache.get(cache_key)
        if entries is None:
            return
        now = datetime.now().isoformat()
        hit_set = set(hit_keys or [])
        for entry_dict in entries:
            if not memory_is_active(entry_dict):
                continue
            entry_dict["rounds_since_settle"] = entry_dict.get("rounds_since_settle", 0) + 1
            if entry_dict.get("key") in hit_set:
                entry_dict["hits"] = entry_dict.get("hits", 0) + 1
                entry_dict["hits_since_settle"] = entry_dict.get("hits_since_settle", 0) + 1
                entry_dict["last_hit_at"] = now

    def apply_patches(self, patches: list[dict]) -> None:
        """把后台结算结果同步进缓存（weight / freq / H / R）。"""
        by_key = {str(p.get("key") or ""): p for p in patches if p.get("key")}
        if not by_key:
            return
        for entries in self._cache.values():
            for entry_dict in entries:
                patch = by_key.get(str(entry_dict.get("key") or ""))
                if patch:
                    entry_dict.update({k: v for k, v in patch.items() if k != "key"})

    def reload(self, cache_key: str | None = None) -> None:
        """从磁盘重新加载记忆条目（清除缓存，下次访问时重新加载）。"""
        self.invalidate(cache_key)

    def load_index(self, cache_key: str, entries: list[dict]) -> None:
        """由外部（ContextManager）异步加载后注入缓存。"""
        self._cache[cache_key] = list(entries)

    def clear(self) -> None:
        """清空所有缓存（不删除磁盘数据）。"""
        self._cache.clear()

    # -- 版本追踪 --

    @property
    def version(self) -> int:
        """当前记忆版本号（每次变更递增）。"""
        return self._version

    @property
    def last_modified(self) -> str:
        """最后修改时间（ISO 格式）。"""
        return self._last_modified

    def _bump_version(self) -> None:
        """递增版本号并更新时间戳。"""
        from datetime import datetime

        self._version += 1
        self._last_modified = datetime.now().isoformat()
        logger.debug("[MemoryStore] 版本更新: version=%d", self._version)

    def get_new_entries_since(
        self, since_version: int, user_id: str, workspace_id: str = ""
    ) -> list[MemoryEntry]:
        """获取指定版本之后新增的记忆条目（增量记忆）。

        用于 ContextManager 检测版本变化后注入增量记忆到 Volatile 区。

        Args:
            workspace_id: 非空时读**工作区级**池（工作区不可见用户级记忆时用，
                避免把全局记忆泄漏进隐藏它的工作区）。
        """
        if self._version <= since_version:
            return []
        entries = (
            self.get_workspace_memories(user_id, workspace_id)
            if workspace_id
            else self.get_user_memories(user_id)
        )
        # 按时间戳排序，返回最新的几条
        try:
            recent = sorted(entries, key=lambda e: e.ts, reverse=True)[:5]
            return recent
        except Exception:
            return entries[:5]

    # -- 查询 --

    def search(
        self,
        query: str,
        user_id: str,
        workspace_id: str | None = None,
        limit: int = 10,
    ) -> list[MemoryEntry]:
        """按关键词搜索记忆条目。"""
        if workspace_id:
            entries = self.get_workspace_memories(user_id, workspace_id)
        else:
            entries = self.get_user_memories(user_id)
        query_lower = query.lower()
        matched = [
            e for e in entries if query_lower in e.value.lower() or query_lower in e.key.lower()
        ]
        return self._sort_entries(matched)[:limit]

    # -- 内部方法 --

    @staticmethod
    def _sort_entries(entries: list[MemoryEntry]) -> list[MemoryEntry]:
        """按 weight 降序 + importance 降序 + key 升序排序（全链路统一口径）。

        旧实现按 `(-importance, type 优先级)` 排序，与注入侧 `relevance × importance`、
        提取侧 `(tier, importance, key)` 三套互不一致；tier 删除后统一为
        动态权重优先、静态重要性兜底，且 key 保证同分时顺序稳定。
        """
        return sorted(
            entries,
            key=lambda e: (
                -effective_weight(e),
                -getattr(e, "importance", 0),
                getattr(e, "key", "") or "",
            ),
        )

    @staticmethod
    def _dict_to_entry(d: dict) -> MemoryEntry:
        """将缓存 dict 转换为 MemoryEntry。"""
        return MemoryEntry(**{k: v for k, v in d.items() if k in MemoryEntry.__dataclass_fields__})

    @classmethod
    def _archived(cls, entries: list[dict] | None) -> list[MemoryEntry]:
        """从缓存原始 dict 中挑出归档条目（保持与其他读取一致的排序口径）。"""
        if not entries:
            return []
        return cls._sort_entries(
            [cls._dict_to_entry(e) for e in entries if memory_is_archived(e)]
        )
