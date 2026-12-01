"""WorkspaceMixin — 工作区 CRUD 与级联删除。

工作区元数据（原 ``workspace.json``）由 ``MetaDB`` 承载，是唯一权威源；
工作区目录 ``workspaces/{ws_id}/`` 仍然保留，承载任务 loop 事件、blob 与
图片等非元数据文件。``workspace_context.json`` 属于会话内运行态、
没有跨实体聚合查询，继续留在文件层。
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class WorkspaceMixin:
    """工作区：元数据在 meta db，workspace_context.json 仍在文件层。"""

    # ── 路径 ──────────────────────────────────────────────────

    @staticmethod
    def _workspace_context_path(workspace_id: str) -> str:
        return f"workspaces/{workspace_id}/workspace_context.json"

    # ── 读取 ───────────────────────────────────────────────────

    async def get_workspace(self, workspace_id: str) -> dict | None:
        """读取单个工作区配置。"""
        return await self._meta.get_workspace(workspace_id)

    async def save_workspace_context(self, workspace_id: str, data: dict) -> None:
        """保存工作空间上下文（read-modify-write，带锁保护）。"""
        path = self._workspace_context_path(workspace_id)
        lock = self._path_lock_registry.get_lock(path)
        async with lock:
            existing = await self._state.read(path) or {}
            existing.update(data)
            await self._state.write(path, existing)

    async def list_workspaces(self, user_id: str) -> list[dict]:
        """列出用户的所有工作空间（按创建时间倒序）。"""
        return await self._meta.list_workspaces(user_id)

    async def count_workspaces(self) -> int:
        """工作区总数（首次启动判定用，不加载任何 payload）。"""
        return await self._meta.count_workspaces()

    # ── 写入 ───────────────────────────────────────────────────

    async def create_workspace(
        self,
        workspace_id: str,
        user_id: str,
        name: str,
        description: str = "",
        is_default: bool = False,
        prompt_overlay: str = "",
        persona_id: str | None = None,
        skill_bindings: list[str] | None = None,
        tool_bindings: list[str] | None = None,
        is_system: bool = False,
        allow_delete: bool | None = None,
        permission_level: str = "approve",
        compression_mode: str = "task",
        user_memory_visible: bool | None = None,
    ) -> dict:
        """创建工作空间，写入工作区元数据并确保目录存在。

        Args:
            persona_id: 绑定的人设 ID（人设列表中的），None 表示用全局默认人设。
            is_system: 系统内置工作区标记（general/channel），不可编辑/删除。
            allow_delete: 是否允许删除。None 时自动推断：
                系统工作区/默认工作区为 False，其余为 True。
            permission_level: 电脑能力权限级别（local/approve/full）。
            compression_mode: 上下文压缩模式（task/chat），见
                docs/审查与方案/上下文管线架构方案.md §4。
            user_memory_visible: 是否可见用户级（全局）记忆。None 时按内置约定推断：
                系统工作区 True（且不可修改），其余工作区 False。见
                docs/设计文档/配置说明.md §4.6。
        """
        if allow_delete is None:
            allow_delete = not is_system and not is_default
        if user_memory_visible is None:
            user_memory_visible = bool(is_system)

        now = datetime.now().isoformat()
        ws_data: dict = {
            "workspace_id": workspace_id,
            "user_id": user_id,
            "name": name,
            "description": description,
            "is_default": is_default,
            "is_system": is_system,
            "allow_delete": allow_delete,
            "persona_id": persona_id,
            "prompt_overlay": prompt_overlay,
            "permission_level": permission_level,
            "compression_mode": compression_mode,
            "user_memory_visible": bool(user_memory_visible),
            "created_at": now,
            "updated_at": now,
        }
        if skill_bindings is not None:
            ws_data["skill_bindings"] = skill_bindings
        if tool_bindings is not None:
            ws_data["tool_bindings"] = tool_bindings
        # 元数据不再落 workspace.json，目录需要显式创建（原实现靠写文件隐式建目录）
        if not self._is_memory_dir():
            ws_dir = Path(self._base_dir) / "workspaces" / workspace_id
            await asyncio.to_thread(ws_dir.mkdir, parents=True, exist_ok=True)
        await self._meta.upsert_workspace(ws_data)
        logger.info("Created workspace: %s (%s)", workspace_id, name)
        return ws_data

    async def update_workspace(self, workspace_id: str, data: dict) -> dict | None:
        """更新工作空间；不存在时返回 None（不隐式创建）。"""
        # 不允许修改 workspace_id
        data = {k: v for k, v in data.items() if k != "workspace_id"}
        data["updated_at"] = datetime.now().isoformat()
        updated = await self._meta.patch_workspace(workspace_id, data)
        if updated is None:
            logger.warning("Workspace not found for update: %s", workspace_id)
            return None
        logger.info("Updated workspace: %s", workspace_id)
        return updated

    # ── 删除 ───────────────────────────────────────────────────

    async def delete_workspace(self, workspace_id: str) -> bool:
        """删除工作空间（含其下任务目录、会话与元数据）。级联删除关联会话。"""
        from crescent.core.paths import workspace_dir

        ws_dir = workspace_dir(workspace_id, base=self._base_dir)
        dir_existed = ws_dir.is_dir()

        # 级联删除该 workspace 关联的会话
        await self._delete_workspace_sessions(workspace_id)

        # 再删整个 workspace 目录（任务 loop 事件、blob、图片都在其中）
        if dir_existed:
            await asyncio.to_thread(shutil.rmtree, ws_dir)
        rows = await self._meta.delete_workspace(workspace_id)
        if not dir_existed and not rows:
            logger.warning("Workspace not found for delete: %s", workspace_id)
            return False
        logger.info("Deleted workspace: %s", workspace_id)
        return True

    async def _delete_workspace_sessions(self, workspace_id: str) -> int:
        """删除指定 workspace 下的所有会话（级联删除）。"""
        sessions = await self._meta.list_sessions_by_workspace(
            workspace_id, include_payload=False
        )
        deleted = 0
        for s in sessions:
            sid = s.get("session_id", "")
            if sid:
                await self.delete_session(sid)
                deleted += 1
        if deleted:
            logger.info("Cascade deleted %d sessions for workspace %s", deleted, workspace_id)
        return deleted
