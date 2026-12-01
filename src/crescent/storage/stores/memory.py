"""MemoryMixin — 记忆条目（SQLite 权威源）+ 提取游标（文件层）。

记忆条目 2026-10-14 由 ``memory_entries.jsonl`` 迁入 ``data/crescent.db`` 的
``memory`` 表（docs/审查与方案/记忆类型定义与生命周期改造方案.md §9.6）：

- 收益是**语义**而非速度：软删 / 归档、命中记账、权重结算都需要 UPDATE 语义，
  旧 JSONL 每次都要 read_all + 全量 rewrite（这正是 access 信号被污染的根源）；
- 归档条目不再进热路径，因此「不永久删除」几乎零成本；
- 向量以 BLOB 存列，召回时全量载入内存算余弦（≤200 条 ≈ 0.8MB，不引入向量库）。

对外方法签名与旧 JSONL 版本保持一致（上层调用点零改动），返回仍是 ``list[dict]``。
游标（``memory_cursor.json``）小体量、append-only、无按字段查询需求，暂留文件层。
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime

from crescent.models.memory import (
    INVALIDATE_SUPERSEDED,
    INVALIDATE_USER_DELETED,
    STATUS_ARCHIVED,
    STATUS_DELETED,
    MemoryEntry,
)

logger = logging.getLogger(__name__)


class MemoryMixin:
    """记忆条目读取 / 写入 / 记账 / 归档 + 提取游标。"""

    # ── 条目读取 ───────────────────────────────────────────────

    async def get_user_memory(self, user_id: str) -> list[dict]:
        """读取用户级记忆条目（全部状态，未排序）。"""
        return await self._meta.list_memory_entries(scope="user", user_id=user_id)

    async def get_workspace_memory(self, workspace_id: str) -> list[dict]:
        """读取工作区级记忆条目（全部状态，未排序）。"""
        return await self._meta.list_memory_entries(scope="workspace", workspace_id=workspace_id)

    async def get_memory_pool(self, user_id: str, workspace_id: str) -> list[dict]:
        """读取召回候选池：该用户的用户级记忆 + 该工作区的工作区级记忆（仅 active）。"""
        return await self._meta.list_memory_pool(user_id, workspace_id)

    async def get_memory_entry(self, key: str) -> dict | None:
        """按 key 读取单条记忆（含归档）。"""
        return await self._meta.get_memory_entry(key)

    async def count_memory_entries(self, **filters) -> int:
        """记忆条数统计（迁移幂等检查 / 测试用）。"""
        return await self._meta.count_memory_entries(**filters)

    # ── 写入 ───────────────────────────────────────────────────

    async def append_memory_entry(
        self,
        user_id: str,
        entry: MemoryEntry,
        workspace_id: str | None = None,
    ) -> None:
        """写入一条记忆（UPSERT by key）。

        ``scope="workspace"`` 时必须提供非空 workspace_id（归属仍由 entry.scope 决定）。
        """
        if entry.scope == "workspace" and not workspace_id:
            raise ValueError(
                f"workspace 级记忆必须指定 workspace_id: type={entry.type}, key={entry.key}"
            )
        data = asdict(entry)
        data["user_id"] = user_id
        data["workspace_id"] = workspace_id if entry.scope == "workspace" else ""
        await self._meta.upsert_memory_entry(data, replace_payload=True)
        logger.debug(
            "写入记忆: scope=%s, user_id=%s, ws=%s, type=%s, key=%s",
            entry.scope,
            user_id,
            workspace_id,
            entry.type,
            entry.key,
        )

    async def update_memory_entry(
        self,
        user_id: str,
        key: str,
        updates: dict,
        workspace_id: str | None = None,
    ) -> bool:
        """按 key 局部更新该条记忆（用户可见字段 / 结算字段），返回是否命中。

        ``value`` / ``tags`` / ``source`` 等字段落在 payload 里、SQL 层没有对应列，
        局部 UPDATE 只会改列并让读回值被旧 payload 覆盖 —— 因此这里统一走
        「读出整行 → 合并 → 整行 UPSERT（payload 覆盖）」这条正确路径。
        """
        row = await self._meta.get_memory_entry(key)
        if row is None:
            return False
        merged = {**row, **updates, "key": key}
        merged.setdefault("user_id", user_id)
        await self._meta.upsert_memory_entry(merged, replace_payload=True)
        return True

    async def patch_memory_entries(self, patches: list[dict]) -> int:
        """批量局部更新（定时结算：weight / freq / H / R），返回更新行数。"""
        return await self._meta.batch_patch_memory_entries(patches)

    async def save_memory_entries(
        self,
        user_id: str,
        entries: list[dict],
        workspace_id: str | None = None,
    ) -> None:
        """全量写回指定作用域的条目集合（不在列表里的 key 将被删除）。

        语义等价于旧 JSONL 版本的整文件 rewrite（合并 / 维护后回写用）。
        """
        scope = "workspace" if workspace_id else "user"
        await self._meta.replace_memory_scope(
            entries, user_id, workspace_id or "", scope
        )

    async def set_memory_embedding(
        self, key: str, embedding: list[float] | None, model: str = ""
    ) -> bool:
        """写入 / 清除某条记忆的向量（换模型后需重算时传 None 清空）。"""
        if embedding is None:
            return await self._meta.clear_memory_embedding(key, model) > 0
        row = await self._meta.patch_memory_entry(
            key, {"key": key, "embedding": embedding, "embedding_model": model}
        )
        return row is not None

    async def delete_memory_entry(
        self,
        user_id: str,
        key: str,
        workspace_id: str | None = None,
    ) -> bool:
        """用户删除：软删（``status=deleted`` + ``invalidate_reason=user_deleted``）。

        条目仍可在记忆页检索 / 恢复；归档走 ``archive_memory_entries``（带具体原因）。
        """
        updated = await self.archive_memory_entries(
            [key], INVALIDATE_USER_DELETED, status=STATUS_DELETED
        )
        return updated > 0

    async def archive_memory_entries(
        self,
        keys: list[str],
        reason: str = INVALIDATE_SUPERSEDED,
        status: str = STATUS_ARCHIVED,
    ) -> int:
        """批量归档 / 软删（supersede / 衰减 / 被合并），返回受影响行数。"""
        if not keys:
            return 0
        return await self._meta.archive_memory_entries(
            keys, reason, status, datetime.now().isoformat()
        )

    async def delete_memory_entries_hard(self, keys: list[str]) -> int:
        """物理删除（仅迁移脚本 / 测试清理用）。"""
        return await self._meta.delete_memory_entries(keys)

    # ── 记账（每 task 一次，docs §9.4） ────────────────────────

    async def record_memory_round(
        self,
        user_id: str,
        workspace_id: str | None,
        hit_keys: list[str],
        scope: str = "user",
    ) -> int:
        """记账一轮：候选池全部 active 条目 +1 轮曝光，命中条目 +1 命中。

        「命中」= 本轮与该条相似度 ≥ τ_hit（判定在调用方完成），
        不再用旧的「被注入即 +1」（那衡量的是存在多久，不是有用性）。
        `scope` 指定记哪个池子：`user`（按 user_id）或 `workspace`（按 workspace_id）。
        """
        return await self._meta.bump_memory_rounds(
            user_id, workspace_id or "", hit_keys, datetime.now().isoformat(), scope
        )

    # ── Memory Cursor（提取游标，随 session 目录存放） ──────────

    async def load_session_cursor(self, session_id: str) -> dict:
        """读取单个 session 的记忆提取游标，不存在时返回空 dict。"""
        data = await self._state.read(self._session_memory_cursor_path(session_id))
        return data or {}

    async def save_session_cursor(self, session_id: str, entry: dict) -> None:
        """写入单个 session 的记忆提取游标（锁内整文件覆盖）。

        跨 session 已由文件隔离；锁用于防同 session 重入的第二道保险。
        """
        path = self._session_memory_cursor_path(session_id)
        await self.write_with_lock(path, lambda _: entry)

    async def delete_session_cursor(self, session_id: str) -> None:
        """删除单个 session 的记忆提取游标（/clear 清空消息后游标一并失效）。"""
        await self._state.delete(self._session_memory_cursor_path(session_id))
