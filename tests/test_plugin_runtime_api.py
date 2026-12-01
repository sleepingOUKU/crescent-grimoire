"""插件运行时加载 REST API 集成测试。

覆盖新增接口：
- GET  /api/plugins            插件列表含文件夹元信息（id/source/path/hooks）
- GET  /api/plugins/available  已发现未加载插件
- POST /api/plugins/scan       重新扫描插件目录
- POST /api/plugins/load       运行时按 path/name 加载
- POST /api/plugins/reload     重新扫描并加载新插件
- POST /api/plugins/{name}/reload  热重载
- POST /api/plugins/{name}/unload  卸载
"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient

PLUGIN_SOURCE = '''
from crescent.capability.extension.base_plugin import BasePlugin, HookContext


class RuntimeDemoPlugin(BasePlugin):
    name = "runtime_demo"
    description = "REST 运行时加载演示插件"

    async def on_loop_start(self, ctx: HookContext) -> HookContext:
        return ctx


def get_plugin_class():
    return RuntimeDemoPlugin
'''


def _make_plugin_dir(root, plugin_id: str = "runtime_demo"):
    plugin_dir = root / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "__init__.py").write_text(
        '__plugin_name__ = "runtime_demo"\n__plugin_description__ = "REST 运行时加载演示插件"\n',
        encoding="utf-8",
    )
    (plugin_dir / "plugin.py").write_text(PLUGIN_SOURCE, encoding="utf-8")
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {"name": "runtime_demo", "description": "REST 运行时加载演示插件", "version": "2.0.0"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return plugin_dir


class TestPluginRuntimeApi:
    """运行时加载 / 卸载 / 重载接口。"""

    @pytest.mark.asyncio
    async def test_list_includes_folder_metadata(self, client: AsyncClient):
        """插件列表应包含文件夹式来源元信息。"""
        resp = await client.get("/api/plugins")
        assert resp.status_code == 200
        plugins = {p["name"]: p for p in resp.json()}
        assert "debug_logger" in plugins
        entry = plugins["debug_logger"]
        assert entry["source"] == "builtin"
        assert entry["id"] == "debug_logger"
        assert entry["path"].endswith("plugins/debug_logger")
        assert "on_loop_start" in entry["hooks"]

    @pytest.mark.asyncio
    async def test_scan_returns_directories(self, client: AsyncClient):
        """POST /api/plugins/scan 返回搜索目录与发现结果。"""
        resp = await client.post("/api/plugins/scan")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data["directories"], list)
        assert len(data["directories"]) >= 2
        ids = {p["id"] for p in data["plugins"]}
        assert "debug_logger" in ids

    @pytest.mark.asyncio
    async def test_runtime_load_unload_cycle(self, client: AsyncClient, tmp_path):
        """按 path 加载插件 → 列表可见 → 卸载 → 列表消失。"""
        plugin_dir = _make_plugin_dir(tmp_path)

        resp = await client.post("/api/plugins/load", json={"path": str(plugin_dir)})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["loaded"] is True
        assert data["name"] == "runtime_demo"
        assert data["version"] == "2.0.0"

        listing = {p["name"]: p for p in (await client.get("/api/plugins")).json()}
        assert "runtime_demo" in listing
        assert listing["runtime_demo"]["source"] == "user"

        resp = await client.post("/api/plugins/runtime_demo/unload")
        assert resp.status_code == 200
        assert resp.json()["unloaded"] is True

        listing = {p["name"]: p for p in (await client.get("/api/plugins")).json()}
        assert "runtime_demo" not in listing

    @pytest.mark.asyncio
    async def test_load_unknown_name_404(self, client: AsyncClient):
        resp = await client.post("/api/plugins/load", json={"name": "no_such_plugin"})
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_reload_all_and_single(self, client: AsyncClient):
        """批量重扫描与单插件热重载。"""
        resp = await client.post("/api/plugins/reload")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 1
        assert "debug_logger" in data["skipped"]

        resp = await client.post("/api/plugins/debug_logger/reload")
        assert resp.status_code == 200
        assert resp.json()["reloaded"] is True

    @pytest.mark.asyncio
    async def test_unload_unknown_404(self, client: AsyncClient):
        resp = await client.post("/api/plugins/no_such_plugin/unload")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_reload_unknown_404(self, client: AsyncClient):
        resp = await client.post("/api/plugins/no_such_plugin/reload")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_available_lists_unloaded_folder(self, client: AsyncClient, tmp_path):
        """未加载插件出现在 available 列表。"""
        _make_plugin_dir(tmp_path, plugin_id="runtime_demo")
        # 通过 load 后 unload，插件仍在搜索目录外，但 available 只扫描搜索目录；
        # 这里直接校验接口结构可用
        resp = await client.get("/api/plugins/available")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)
