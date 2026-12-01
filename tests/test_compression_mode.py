"""上下文压缩模式（compression_mode）链路测试。

覆盖链路：模型常量 → 工作区存储 → SessionManager 任务快照 → ConfigManager 模式专属配置。
见 docs/审查与方案/上下文管线架构方案.md §4。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from crescent.core.config_manager import ConfigManager
from crescent.models.context import CompressionConfig
from crescent.models.message import ChannelMessage
from crescent.models.workspace import VALID_COMPRESSION_MODES, Workspace
from crescent.routing.session_manager import SessionManager
from crescent.storage.storage_manager import StorageManager


class _WSStoreStub:
    def __init__(self, workspaces: dict) -> None:
        self._ws = workspaces

    async def get_workspace(self, workspace_id: str):
        return self._ws.get(workspace_id)


class _BoomStore:
    async def get_workspace(self, workspace_id: str):
        raise RuntimeError("store down")


def _make_config(tmp_path: Path, data: dict, name: str = "config.json") -> ConfigManager:
    cfg_path = tmp_path / name
    cfg_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cfg = ConfigManager(str(cfg_path))
    cfg.load()
    return cfg


def _make_sm(workspaces: dict | None = None, storage=None) -> SessionManager:
    sm = SessionManager.__new__(SessionManager)
    sm._config_manager = None
    sm._storage = storage if storage is not None else _WSStoreStub(workspaces or {})
    return sm


# ── 1. 模型常量 ──────────────────────────────────────────────


class TestValidCompressionModes:
    def test_contains_task_and_chat(self):
        assert VALID_COMPRESSION_MODES == {"task", "chat"}

    def test_workspace_default_is_task(self):
        assert Workspace(workspace_id="w1").compression_mode == "task"


# ── 2. 工作区存储 ────────────────────────────────────────────


class TestWorkspaceStoreCompressionMode:
    @pytest.mark.asyncio
    async def test_default_task_written_and_read_back(self, tmp_path: Path):
        storage = StorageManager(base_dir=str(tmp_path))
        await storage.create_workspace(workspace_id="w1", user_id="u1", name="默认")
        ws = await storage.get_workspace("w1")
        assert ws["compression_mode"] == "task"

    @pytest.mark.asyncio
    async def test_explicit_chat_persisted(self, tmp_path: Path):
        storage = StorageManager(base_dir=str(tmp_path))
        await storage.create_workspace(
            workspace_id="general",
            user_id="u1",
            name="通用助手",
            is_system=True,
            compression_mode="chat",
        )
        ws = await storage.get_workspace("general")
        assert ws["compression_mode"] == "chat"

    @pytest.mark.asyncio
    async def test_update_workspace_keeps_mode(self, tmp_path: Path):
        """update_workspace 是 read-modify-write，改名不应丢掉压缩模式。"""
        storage = StorageManager(base_dir=str(tmp_path))
        await storage.create_workspace(
            workspace_id="w1", user_id="u1", name="旧名", compression_mode="chat"
        )
        await storage.update_workspace("w1", {"name": "新名"})
        ws = await storage.get_workspace("w1")
        assert ws["name"] == "新名"
        assert ws["compression_mode"] == "chat"


# ── 3. 任务快照解析（SessionManager） ────────────────────────


class TestResolveCompressionMode:
    @pytest.mark.asyncio
    async def test_workspace_mode_wins(self):
        sm = _make_sm({"w1": {"compression_mode": "chat"}})
        assert await sm._resolve_compression_mode("w1") == "chat"

    @pytest.mark.asyncio
    async def test_missing_workspace_falls_back_to_task(self):
        sm = _make_sm({})
        assert await sm._resolve_compression_mode("nope") == "task"

    @pytest.mark.asyncio
    async def test_missing_key_falls_back_to_task(self):
        sm = _make_sm({"w1": {"name": "无模式字段"}})
        assert await sm._resolve_compression_mode("w1") == "task"

    @pytest.mark.asyncio
    async def test_invalid_mode_falls_back_with_warning(self, caplog):
        sm = _make_sm({"w1": {"compression_mode": "fancy"}})
        with caplog.at_level("WARNING"):
            assert await sm._resolve_compression_mode("w1") == "task"
        assert any("非法" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_storage_error_falls_back_with_warning(self, caplog):
        sm = _make_sm(storage=_BoomStore())
        with caplog.at_level("WARNING"):
            assert await sm._resolve_compression_mode("w1") == "task"
        assert any("读取工作区" in r.message for r in caplog.records)


class TestCreateUserTaskSnapshot:
    @pytest.mark.asyncio
    async def test_snapshot_into_metadata(self):
        sm = _make_sm({"w-chat": {"compression_mode": "chat"}})
        message = ChannelMessage(
            channel_type="qq",
            user_id="u1",
            session_id="s1",
            content="你好",
            workspace_id="w-chat",
        )
        task = await sm._create_user_task(message, "打个招呼")
        assert task.metadata["compression_mode"] == "chat"
        assert task.metadata["workspace_id"] == "w-chat"

    @pytest.mark.asyncio
    async def test_snapshot_defaults_to_task(self):
        sm = _make_sm({})
        message = ChannelMessage(
            channel_type="web",
            user_id="u1",
            session_id="s1",
            content="你好",
            workspace_id="default",
        )
        task = await sm._create_user_task(message, "打个招呼")
        assert task.metadata["compression_mode"] == "task"


# ── 4. ConfigManager 模式专属配置 ────────────────────────────


class TestCompressionConfigModeSection:
    def test_mode_section_overrides_common(self, tmp_path: Path):
        cfg = _make_config(
            tmp_path,
            {
                "compression": {
                    "keep_min_loops": 5,
                    "overview_max_chars": 3000,
                    "chat": {"keep_min_loops": 3, "overview_max_chars": 111},
                }
            },
        )
        chat = cfg.get_compression_config("chat")
        assert chat.keep_min_loops == 3
        assert chat.overview_max_chars == 111
        # 未在 mode 段出现的字段仍取公共段
        task = cfg.get_compression_config("task")
        assert task.keep_min_loops == 5
        assert task.overview_max_chars == 3000

    def test_mode_section_falls_back_to_defaults(self, tmp_path: Path):
        cfg = _make_config(tmp_path, {"compression": {"chat": {"keep_min_loops": 3}}})
        chat = cfg.get_compression_config("chat")
        assert chat.keep_min_loops == 3
        assert chat.compress_trigger_ratio == CompressionConfig().compress_trigger_ratio

    def test_sync_token_threshold_in_mode_section(self, tmp_path: Path):
        cfg = _make_config(
            tmp_path,
            {"compression": {"chat": {"sync_token_threshold": 20000}}},
        )
        chat = cfg.get_compression_config("chat")
        assert chat.token_budget == 20000
        assert chat.token_budget_from_config is True
        # 其他模式不受影响
        task = cfg.get_compression_config("task")
        assert task.token_budget == CompressionConfig().token_budget
        assert task.token_budget_from_config is False

    def test_common_sync_token_threshold_still_applies(self, tmp_path: Path):
        cfg = _make_config(tmp_path, {"compression": {"sync_token_threshold": 50000}})
        assert cfg.get_compression_config("task").token_budget == 50000
        assert cfg.get_compression_config("chat").token_budget == 50000

    def test_non_dict_sections_ignored(self, tmp_path: Path):
        """compression 段或其 mode 子段不是 dict 时不得抛异常。"""
        cfg = _make_config(tmp_path, {"compression": {"chat": "不是字典"}})
        assert cfg.get_compression_config("chat").keep_min_loops == 5
        cfg2 = _make_config(tmp_path, {"compression": ["不是字典"]}, name="c2.json")
        assert cfg2.get_compression_config("chat").keep_min_loops == 5
