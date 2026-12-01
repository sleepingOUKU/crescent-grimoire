"""PluginManager — AgentLoop 中间件管理器。

管理 BasePlugin 的注册/注销，按注册顺序依次 fire() 钩子方法。
支持 HookContext.blocked 阻断机制（仅 on_tool_call 有效）。

插件以**文件夹**为单位存放，由 :class:`PluginLoader` 从以下来源发现：
    - 内置目录 src/crescent/plugins/（source=builtin）
    - 用户目录 data/plugins/（source=user）
    - entry_points crescent.plugins（source=plugin，兼容第三方 pip 包）

本类额外支持**运行时加载**：load_plugin / unload_plugin / reload_plugin / reload_all，
无需重启进程即可新增、卸载或热重载插件。

设计文档: docs/设计文档/能力层_技能工具与插件.md §3
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from crescent.capability.extension.base_plugin import BasePlugin, HookContext, implemented_hooks
from crescent.capability.extension.plugin_loader import (
    SOURCE_USER,
    PluginInfo,
    PluginLoader,
)

logger = logging.getLogger(__name__)


class PluginManager:
    """AgentLoop 中间件管理器。

    职责:
        - 通过 PluginLoader 发现文件夹式插件与 entry_points 插件
        - 注册/注销 Plugin
        - fire() 按注册顺序依次调用指定钩子（跳过 enabled=False 的插件）
        - 运行时 load / unload / reload（热插拔）

    调用链路:
        TaskAgent.execute_loop()
        → PluginManager.fire("on_loop_start", ctx)
        → PluginManager.fire("on_llm_request", ctx)
        → ...（7 个钩子点）
    """

    def __init__(
        self,
        plugin_dirs: Sequence[tuple[Path | str, str]] | None = None,
        loader: PluginLoader | None = None,
    ) -> None:
        self._loader = loader if loader is not None else PluginLoader(plugin_dirs)
        self._plugins: dict[str, BasePlugin] = {}  # name → instance
        self._infos: dict[str, PluginInfo] = {}  # name → info

    # -- 发现与注册 --

    @property
    def loader(self) -> PluginLoader:
        """暴露 PluginLoader（供 API 查询插件目录与可用插件）。"""
        return self._loader

    def discover(self) -> None:
        """扫描所有插件来源并实例化注册（启动时调用）。"""
        infos = self._loader.discover_all()
        for info in infos:
            if self._find_registered(info) is not None:
                info.loaded = True
                continue
            try:
                self._instantiate(info)
            except Exception as e:
                info.loaded = False
                info.error = str(e)
                logger.warning("加载插件失败 %s: %s", info.plugin_id, e)
        logger.info("插件发现完成: 已加载 %d 个插件", len(self._plugins))

    def register(self, plugin: BasePlugin, info: PluginInfo | None = None) -> None:
        """注册一个 Plugin 实例（同名覆盖）。"""
        name = getattr(plugin, "name", "") or plugin.__class__.__name__
        if name in self._plugins:
            logger.debug("插件 %s 已存在，覆盖旧实例", name)
        self._plugins[name] = plugin
        if info is not None:
            info.name = name
            info.loaded = True
            info.error = ""
            self._infos[name] = info

    def unregister(self, name: str) -> None:
        """按名称注销 Plugin（不清理模块，如需彻底卸载用 unload_plugin）。"""
        if self._plugins.pop(name, None) is not None:
            logger.info("已注销插件: %s", name)
        info = self._infos.get(name)
        if info is not None:
            info.loaded = False

    def all_plugins(self) -> list[BasePlugin]:
        """公开：返回已加载插件实例列表（只读视图，供需访问实例属性的调用方）。"""
        return list(self._plugins.values())

    # -- 运行时加载（热插拔） --

    def load_plugin(
        self,
        *,
        name: str | None = None,
        path: str | Path | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """运行时加载插件。

        Args:
            name: 已发现插件目录的 ID 或名称（先扫描插件目录再查找）。
            path: 插件文件夹路径（无需预先位于搜索目录中）。
            source: 覆盖来源标签（默认：path 加载为 user，name 加载保留原来源）。

        Returns:
            插件信息字典（PluginInfo.to_dict()）。

        Raises:
            ValueError: 未提供 name 或 path。
            KeyError: 按 name 未找到插件。
        """
        if path:
            info = self._loader.register_plugin_path(path, source or SOURCE_USER)
        elif name:
            info = self._loader.get(name)
            if info is None:
                self.scan()
                info = self._loader.get(name)
            if info is None:
                raise KeyError(f"未找到插件: {name}")
            if source:
                info.source = source
        else:
            raise ValueError("必须提供插件名称 name 或目录 path")

        self._loader.purge(info)
        self._instantiate(info)
        return info.to_dict()

    def unload_plugin(self, name: str) -> bool:
        """运行时卸载插件：注销实例并清理插件模块。

        Returns:
            是否成功卸载（插件未加载时返回 False）。
        """
        plugin = self._plugins.pop(name, None)
        info = self._infos.pop(name, None)
        if info is None:
            info = self._loader.get(name)
        if info is not None:
            info.loaded = False
            self._loader.purge(info)
        if plugin is None:
            return False
        logger.info("已卸载插件: %s", name)
        return True

    def reload_plugin(self, name: str) -> dict[str, Any]:
        """运行时热重载插件：清理模块 → 重新读取清单 → 重新导入源码。

        Raises:
            KeyError: 插件未加载或缺少来源信息。
        """
        info = self._infos.get(name) or self._loader.get(name)
        if info is None:
            raise KeyError(f"插件 {name} 未加载，无法重载")
        self._plugins.pop(name, None)
        self._infos.pop(name, None)
        self._loader.purge(info)
        if info.path is not None:
            info = self._loader.refresh_info(info)
        self._instantiate(info)
        logger.info("已热重载插件: %s (%s)", info.name, info.path or "entry_point")
        return info.to_dict()

    def reload_all(self) -> dict[str, Any]:
        """重新扫描所有插件目录，并加载新出现的插件（已加载的保持不变）。"""
        infos = self._loader.discover_all()
        loaded: list[str] = []
        skipped: list[str] = []
        failed: list[dict[str, str]] = []
        for info in infos:
            existing = self._find_registered(info)
            if existing is not None:
                info.loaded = True
                self._infos.setdefault(info.name, info)
                skipped.append(info.plugin_id)
                continue
            try:
                self._instantiate(info)
                loaded.append(info.name)
            except Exception as e:
                info.error = str(e)
                failed.append({"id": info.plugin_id, "error": str(e)})
                logger.warning("热加载插件失败 %s: %s", info.plugin_id, e)
        result = {
            "total": len(infos),
            "loaded": loaded,
            "skipped": skipped,
            "failed": failed,
        }
        # 有失败项时升级为 WARNING（单项失败已在循环内 warning，这里给出汇总）
        if failed:
            logger.warning(
                "插件目录重扫描完成: 新增 %d, 已有 %d, 失败 %d",
                len(loaded),
                len(skipped),
                len(failed),
            )
        else:
            logger.info(
                "插件目录重扫描完成: 新增 %d, 已有 %d",
                len(loaded),
                len(skipped),
            )
        return result

    def scan(self) -> list[PluginInfo]:
        """重新扫描插件目录（不实例化），返回发现的插件信息。"""
        infos = self._loader.discover_all()
        for info in infos:
            registered = self._find_registered(info)
            info.loaded = registered is not None
            if registered is not None:
                self._infos[info.name] = info
        return infos

    def available_plugins(self) -> list[dict[str, Any]]:
        """返回已发现但尚未加载的插件（供安装/加载列表展示）。"""
        return [info.to_dict() for info in self.scan() if not info.loaded]

    # -- 内部辅助 --

    def _find_registered(self, info: PluginInfo) -> BasePlugin | None:
        return self._plugins.get(info.name) or self._plugins.get(info.plugin_id)

    def _instantiate(self, info: PluginInfo) -> BasePlugin:
        """导入插件类 → 实例化 → 注册。"""
        plugin_class = self._loader.load_plugin_class(info)
        plugin = plugin_class()
        name = getattr(plugin, "name", "") or plugin.__class__.__name__
        plugin.name = name
        plugin.source = info.source
        if not getattr(plugin, "version", ""):
            plugin.version = info.version
        self.register(plugin, info)
        logger.info("已加载插件: %s (来源=%s)", name, info.source)
        return plugin

    # -- 钩子触发 --

    async def fire(self, hook_name: str, ctx: HookContext) -> HookContext:
        """按注册顺序依次调用所有 Plugin 的指定钩子（跳过已禁用的插件）。

        Args:
            hook_name: 钩子名称（on_loop_start / on_llm_request / ...）。
            ctx: 在钩子间传递的上下文对象。

        Returns:
            经过所有 Plugin 处理后的 HookContext。
            若 ctx.blocked 为 True，调用方应中止后续执行。
        """
        for plugin in self._plugins.values():
            if not getattr(plugin, "enabled", True):
                continue
            hook = getattr(plugin, hook_name, None)
            if hook is None:
                continue
            try:
                if inspect.iscoroutinefunction(hook):
                    ctx = await hook(ctx)
                else:
                    ctx = hook(ctx)
            except Exception as e:
                logger.error("Plugin %s.%s failed: %s", plugin.name, hook_name, e)
            if ctx.blocked:
                logger.info("Plugin %s blocked execution: %s", plugin.name, ctx.block_reason)
                break
        return ctx

    # -- 查询 --

    def list_plugins(self) -> list[dict[str, Any]]:
        """列出所有已注册 Plugin 及其状态。"""
        return [{"name": p.name, "description": p.description} for p in self._plugins.values()]

    def list_plugin_details(self) -> list[dict[str, Any]]:
        """列出已注册插件的完整信息（含来源、路径、钩子、启用状态）。"""
        details: list[dict[str, Any]] = []
        for name, plugin in self._plugins.items():
            info = self._infos.get(name)
            details.append(
                {
                    "name": name,
                    "description": getattr(plugin, "description", ""),
                    "source": getattr(plugin, "source", info.source if info else "plugin"),
                    "enabled": getattr(plugin, "enabled", True),
                    "version": getattr(plugin, "version", info.version if info else "0.1.0"),
                    "id": info.plugin_id if info else name,
                    "path": str(info.path) if info and info.path else "",
                    "hooks": implemented_hooks(plugin),
                }
            )
        return details

    def get_plugin(self, name: str) -> BasePlugin | None:
        """按名称获取 Plugin 实例。"""
        return self._plugins.get(name)

    def get_info(self, name: str) -> PluginInfo | None:
        """按名称获取 Plugin 元信息。"""
        return self._infos.get(name) or self._loader.get(name)
