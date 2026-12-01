"""文件夹式插件加载器与运行时热插拔测试。

覆盖:
1. 内置插件从 src/crescent/plugins/ 文件夹发现（不再依赖 entry_points）
2. plugin.json 清单 / __init__.py 元信息读取（不执行插件代码）
3. 运行时按目录加载（load_plugin）
4. 热重载读取最新源码（reload_plugin）
5. 卸载（unload_plugin）与重新扫描（reload_all / available_plugins）
6. enabled=False 的插件不参与钩子触发
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from crescent.capability.extension.base_plugin import HookContext
from crescent.capability.extension.plugin_manager import PluginManager

PLUGIN_SOURCE = '''
from crescent.capability.extension.base_plugin import BasePlugin, HookContext


class DemoPlugin(BasePlugin):
    name = "demo_plugin"
    description = "测试插件"
    version = "1.2.3"

    async def on_loop_start(self, ctx: HookContext) -> HookContext:
        ctx.data["mark"] = {mark!r}
        return ctx


def get_plugin_class():
    return DemoPlugin
'''


def _write_plugin(
    root: Path,
    plugin_id: str = "demo_plugin",
    *,
    mark: str = "v1",
    manifest: dict | None = None,
    init_meta: bool = True,
) -> Path:
    """在 root 下创建一个文件夹式插件，返回插件目录。"""
    plugin_dir = root / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    if init_meta:
        (plugin_dir / "__init__.py").write_text(
            '__plugin_name__ = "demo_plugin"\n'
            '__plugin_description__ = "来自 __init__.py 的描述"\n'
            '__plugin_version__ = "0.0.1"\n',
            encoding="utf-8",
        )
    (plugin_dir / "plugin.py").write_text(PLUGIN_SOURCE.format(mark=mark), encoding="utf-8")
    if manifest is not None:
        import json

        (plugin_dir / "plugin.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
    return plugin_dir


def _manager(root: Path) -> PluginManager:
    return PluginManager(plugin_dirs=[(root, "user")])


async def _fire_mark(pm: PluginManager, plugin_name: str = "demo_plugin") -> dict:
    ctx = HookContext(task_id="t")
    await pm.fire("on_loop_start", ctx)
    return ctx.data


# ═══════════════════════════════════════════════════════════════════════════════
# 发现
# ═══════════════════════════════════════════════════════════════════════════════


def test_builtin_plugin_discovered_from_folder():
    """内置 debug_logger 应从文件夹被发现，且带来源与路径元信息。"""
    pm = PluginManager()
    pm.discover()

    plugin = pm.get_plugin("debug_logger")
    assert plugin is not None
    info = pm.get_info("debug_logger")
    assert info is not None
    assert info.source == "builtin"
    assert info.path is not None and info.path.name == "debug_logger"
    assert (info.path / "plugin.json").exists()
    # 钩子元信息来自 implemented_hooks
    details = {d["name"]: d for d in pm.list_plugin_details()}
    assert "on_loop_start" in details["debug_logger"]["hooks"]


def test_discover_loads_folder_plugin(tmp_path: Path):
    """discover() 应自动加载搜索目录中的插件文件夹。"""
    _write_plugin(tmp_path)
    pm = _manager(tmp_path)
    pm.discover()

    assert pm.get_plugin("demo_plugin") is not None
    assert asyncio.run(_fire_mark(pm))["mark"] == "v1"


def test_manifest_overrides_init_metadata(tmp_path: Path):
    """plugin.json 清单优先于 __init__.py 元信息，且无需执行插件代码。"""
    _write_plugin(
        tmp_path,
        manifest={"name": "manifest_name", "description": "清单描述", "version": "9.9.9"},
    )
    pm = _manager(tmp_path)
    infos = pm.scan()  # 只扫描不加载

    info = next(i for i in infos if i.plugin_id == "demo_plugin")
    assert info.name == "manifest_name"
    assert info.description == "清单描述"
    assert info.version == "9.9.9"
    assert info.loaded is False
    assert pm.available_plugins(), "未加载插件应出现在 available_plugins()"


def test_init_metadata_read_without_manifest(tmp_path: Path):
    """无 plugin.json 时用 AST 读取 __init__.py 元信息。"""
    _write_plugin(tmp_path)
    pm = _manager(tmp_path)
    infos = pm.scan()

    info = next(i for i in infos if i.plugin_id == "demo_plugin")
    assert info.description == "来自 __init__.py 的描述"


# ═══════════════════════════════════════════════════════════════════════════════
# 运行时加载 / 热重载 / 卸载
# ═══════════════════════════════════════════════════════════════════════════════


def test_runtime_load_from_path(tmp_path: Path):
    """按目录路径运行时加载插件（无需预先位于搜索目录）。"""
    plugin_dir = _write_plugin(tmp_path)
    pm = _manager(tmp_path / "empty")
    pm.discover()
    assert pm.get_plugin("demo_plugin") is None

    info = pm.load_plugin(path=str(plugin_dir))
    assert info["name"] == "demo_plugin"
    assert info["source"] == "user"
    assert pm.get_plugin("demo_plugin") is not None
    assert asyncio.run(_fire_mark(pm))["mark"] == "v1"


def test_runtime_load_by_name(tmp_path: Path):
    """按插件 ID 运行时加载（先扫描目录再查找）。"""
    _write_plugin(tmp_path)
    pm = _manager(tmp_path)

    info = pm.load_plugin(name="demo_plugin")
    assert info["id"] == "demo_plugin"
    assert pm.get_plugin("demo_plugin") is not None


def test_runtime_load_unknown_name_raises(tmp_path: Path):
    pm = _manager(tmp_path)
    with pytest.raises(KeyError):
        pm.load_plugin(name="not_exists")


def test_hot_reload_picks_up_source_change(tmp_path: Path):
    """修改磁盘源码后 reload_plugin 应立即生效（含同秒同长度改动）。"""
    plugin_dir = _write_plugin(tmp_path, mark="v1")
    pm = _manager(tmp_path)
    pm.discover()
    assert asyncio.run(_fire_mark(pm))["mark"] == "v1"

    (plugin_dir / "plugin.py").write_text(PLUGIN_SOURCE.format(mark="v2"), encoding="utf-8")
    pm.reload_plugin("demo_plugin")

    assert asyncio.run(_fire_mark(pm))["mark"] == "v2"


def test_unload_removes_plugin_and_reload_all_restores(tmp_path: Path):
    """卸载后不再触发钩子，重新扫描可再次加载。"""
    _write_plugin(tmp_path)
    pm = _manager(tmp_path)
    pm.discover()
    assert pm.get_plugin("demo_plugin") is not None

    assert pm.unload_plugin("demo_plugin") is True
    assert pm.get_plugin("demo_plugin") is None
    assert pm.unload_plugin("demo_plugin") is False

    result = pm.reload_all()
    assert "demo_plugin" in result["loaded"]
    assert pm.get_plugin("demo_plugin") is not None


def test_reload_all_reports_new_and_skipped(tmp_path: Path):
    """reload_all 区分新加载与已存在，并返回失败明细。"""
    _write_plugin(tmp_path)
    pm = _manager(tmp_path)
    first = pm.reload_all()
    assert "demo_plugin" in first["loaded"]

    second = pm.reload_all()
    assert second["loaded"] == []
    assert "demo_plugin" in second["skipped"]


def test_reload_plugin_reloads_manifest_metadata(tmp_path: Path):
    """热重载会重新读取 plugin.json（描述变更可见）。"""
    _write_plugin(tmp_path, manifest={"name": "demo_plugin", "description": "旧描述"})
    pm = _manager(tmp_path)
    pm.discover()

    _write_plugin(tmp_path, manifest={"name": "demo_plugin", "description": "新描述"})
    info = pm.reload_plugin("demo_plugin")
    assert info["description"] == "新描述"


def test_disabled_plugin_skips_hooks(tmp_path: Path):
    """enabled=False 时 fire() 跳过该插件。"""
    _write_plugin(tmp_path)
    pm = _manager(tmp_path)
    pm.discover()

    plugin = pm.get_plugin("demo_plugin")
    assert plugin is not None
    plugin.enabled = False
    assert asyncio.run(_fire_mark(pm)) == {}

    plugin.enabled = True
    assert asyncio.run(_fire_mark(pm))["mark"] == "v1"


def test_broken_plugin_reports_error(tmp_path: Path):
    """加载失败的插件不阻断其他插件发现，错误写入 info.error。"""
    _write_plugin(tmp_path, plugin_id="good")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "plugin.py").write_text("this is not valid python !!!", encoding="utf-8")

    pm = _manager(tmp_path)
    pm.discover()

    assert pm.get_plugin("demo_plugin") is not None
    infos = {i.plugin_id: i for i in pm.loader.all_infos()}
    assert infos["broken"].error
    assert infos["broken"].loaded is False
