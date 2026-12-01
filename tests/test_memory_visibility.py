"""工作区级「用户级（全局）记忆可见性」测试。

覆盖链路：纯函数口径 → 异步解析（fail-open）→ 工作区存储往返（payload 键）。
见 docs/设计文档/配置说明.md §4.6。

行为契约：
- 系统工作区（is_system）恒可见，且配置不可覆盖；
- 其他工作区默认不可见（旧数据同口径），显式配置优先；
- 工作区记录读不到时按可见处理（fail-open，保持历史行为）。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from crescent.capability.memory.visibility import resolve_workspace_user_memory_visible
from crescent.models.workspace import (
    USER_MEMORY_VISIBLE_KEY,
    Workspace,
    resolve_user_memory_visible,
)
from crescent.storage.storage_manager import StorageManager


class _WSStoreStub:
    """只实现 get_workspace 的存储替身。"""

    def __init__(self, workspace) -> None:
        self._workspace = workspace

    async def get_workspace(self, workspace_id: str):
        return self._workspace


class _BoomStore:
    async def get_workspace(self, workspace_id: str):
        raise RuntimeError("store down")


# ── 1. 纯函数口径 ────────────────────────────────────────────


class TestResolveUserMemoryVisible:
    def test_system_workspace_always_visible(self):
        """系统工作区：即使被写成 False 也恒可见（内置约定不可改）。"""
        assert resolve_user_memory_visible({"is_system": True}) is True
        assert resolve_user_memory_visible(
            {"is_system": True, USER_MEMORY_VISIBLE_KEY: False}
        ) is True

    def test_explicit_flag_wins_for_normal_workspace(self):
        assert resolve_user_memory_visible({USER_MEMORY_VISIBLE_KEY: True}) is True
        assert resolve_user_memory_visible({USER_MEMORY_VISIBLE_KEY: False}) is False

    def test_missing_flag_defaults_to_invisible(self):
        """旧数据没有该键 → 不可见（新口径默认值）。"""
        assert resolve_user_memory_visible({"name": "旧工作区"}) is False

    def test_missing_workspace_falls_back_to_visible(self):
        """读不到工作区记录 → 可见（fail-open，保持历史行为）。"""
        assert resolve_user_memory_visible(None) is True
        assert resolve_user_memory_visible({}) is True

    def test_non_dict_treated_as_missing(self):
        """非 dict（测试替身 / 异常返回）按「读不到」处理。"""
        assert resolve_user_memory_visible(object()) is True  # type: ignore[arg-type]


# ── 2. 异步解析（storage 读取 + fail-open） ──────────────────


class TestResolveWorkspaceUserMemoryVisible:
    @pytest.mark.asyncio
    async def test_reads_workspace_flag(self):
        store = _WSStoreStub({USER_MEMORY_VISIBLE_KEY: True})
        assert await resolve_workspace_user_memory_visible(store, "w1") is True
        store = _WSStoreStub({USER_MEMORY_VISIBLE_KEY: False})
        assert await resolve_workspace_user_memory_visible(store, "w1") is False

    @pytest.mark.asyncio
    async def test_system_workspace_visible(self):
        store = _WSStoreStub({"is_system": True, USER_MEMORY_VISIBLE_KEY: False})
        assert await resolve_workspace_user_memory_visible(store, "general") is True

    @pytest.mark.asyncio
    async def test_empty_workspace_id_is_visible(self):
        assert await resolve_workspace_user_memory_visible(None, "") is True

    @pytest.mark.asyncio
    async def test_storage_without_get_workspace_is_visible(self):
        class _Bare:
            pass

        assert await resolve_workspace_user_memory_visible(_Bare(), "w1") is True

    @pytest.mark.asyncio
    async def test_storage_error_falls_back_to_visible(self):
        assert await resolve_workspace_user_memory_visible(_BoomStore(), "w1") is True


# ── 3. 工作区存储往返（payload 键） ──────────────────────────


class TestWorkspaceStoreUserMemoryVisible:
    @pytest.mark.asyncio
    async def test_default_invisible_for_normal_workspace(self, tmp_path: Path):
        storage = StorageManager(base_dir=str(tmp_path))
        await storage.create_workspace(workspace_id="w1", user_id="u1", name="普通")
        ws = await storage.get_workspace("w1")
        assert ws[USER_MEMORY_VISIBLE_KEY] is False
        assert resolve_user_memory_visible(ws) is False

    @pytest.mark.asyncio
    async def test_default_visible_for_system_workspace(self, tmp_path: Path):
        storage = StorageManager(base_dir=str(tmp_path))
        await storage.create_workspace(
            workspace_id="general", user_id="u1", name="通用助手", is_system=True
        )
        ws = await storage.get_workspace("general")
        assert ws[USER_MEMORY_VISIBLE_KEY] is True
        assert resolve_user_memory_visible(ws) is True

    @pytest.mark.asyncio
    async def test_explicit_true_persisted_and_survives_update(self, tmp_path: Path):
        """payload 键：显式开启后改名不应丢失（update 是 read-modify-write）。"""
        storage = StorageManager(base_dir=str(tmp_path))
        await storage.create_workspace(
            workspace_id="w1",
            user_id="u1",
            name="旧名",
            user_memory_visible=True,
        )
        assert resolve_user_memory_visible(await storage.get_workspace("w1")) is True

        await storage.update_workspace("w1", {"name": "新名"})
        ws = await storage.get_workspace("w1")
        assert ws["name"] == "新名"
        assert ws[USER_MEMORY_VISIBLE_KEY] is True

    @pytest.mark.asyncio
    async def test_toggle_off_via_update(self, tmp_path: Path):
        storage = StorageManager(base_dir=str(tmp_path))
        await storage.create_workspace(
            workspace_id="w1", user_id="u1", name="w", user_memory_visible=True
        )
        await storage.update_workspace("w1", {USER_MEMORY_VISIBLE_KEY: False})
        assert resolve_user_memory_visible(await storage.get_workspace("w1")) is False

    @pytest.mark.asyncio
    async def test_legacy_row_without_key_is_invisible(self, tmp_path: Path):
        """模拟旧数据：直接落一行没有该键的工作区记录。"""
        storage = StorageManager(base_dir=str(tmp_path))
        await storage._meta.upsert_workspace(
            {"workspace_id": "legacy", "user_id": "u1", "name": "旧数据"}
        )
        ws = await storage.get_workspace("legacy")
        assert USER_MEMORY_VISIBLE_KEY not in ws
        assert resolve_user_memory_visible(ws) is False


# ── 4. 模型默认值 ────────────────────────────────────────────


class TestWorkspaceModel:
    def test_dataclass_default_is_none(self):
        """dataclass 默认 None = 未配置，由 resolve_user_memory_visible 解析。"""
        assert Workspace(workspace_id="w1").user_memory_visible is None


# ── 5. 导出动作不得绕过可见性 ────────────────────────────────


class _ExportStorageStub:
    """platform_manager 导出用替身：两份记忆池 + 会话/任务空表。"""

    def __init__(self, workspace) -> None:
        self._workspace = workspace
        self.user_calls = 0
        self.ws_calls = 0

    async def get_workspace(self, workspace_id: str):
        return self._workspace

    async def get_user_memory(self, user_id: str) -> list[dict]:
        self.user_calls += 1
        return [{"key": "g1", "type": "fact", "value": "全局记忆", "status": "active"}]

    async def get_workspace_memory(self, workspace_id: str) -> list[dict]:
        self.ws_calls += 1
        return [{"key": "w1", "type": "fact", "value": "工作区记忆", "status": "active"}]

    async def list_sessions(self, user_id: str) -> list:
        return []

    async def list_tasks(self, user_id: str) -> list:
        return []


class TestPlatformExportRespectsVisibility:
    """`platform_manager` 的 export_data 也是「读记忆」，必须同口径收敛。"""

    def _ctx(self, storage) -> SimpleNamespace:
        return SimpleNamespace(
            storage_manager=storage, extras={"workspace_id": "ws1"}
        )

    @pytest.mark.asyncio
    async def test_invisible_exports_workspace_pool_only(self):
        from crescent.capability.tool.builtins.platform_tools import PlatformManagerTool

        storage = _ExportStorageStub({USER_MEMORY_VISIBLE_KEY: False})
        res = await PlatformManagerTool._export_data({}, self._ctx(storage))

        assert res.success is True
        payload = json.loads(res.result.split(":\n", 1)[1])
        assert payload["memories_scope"] == "workspace"
        assert [e["key"] for e in payload["memories"]] == ["w1"]
        assert storage.user_calls == 0

    @pytest.mark.asyncio
    async def test_visible_exports_user_pool(self):
        from crescent.capability.tool.builtins.platform_tools import PlatformManagerTool

        storage = _ExportStorageStub({USER_MEMORY_VISIBLE_KEY: True})
        res = await PlatformManagerTool._export_data({}, self._ctx(storage))

        payload = json.loads(res.result.split(":\n", 1)[1])
        assert payload["memories_scope"] == "user"
        assert [e["key"] for e in payload["memories"]] == ["g1"]
        assert storage.ws_calls == 0
