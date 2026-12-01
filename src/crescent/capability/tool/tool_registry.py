"""Tool registry — tool registration and entry_points discovery."""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
from pathlib import Path

from crescent.capability.tool.base import BaseTool

logger = logging.getLogger(__name__)


class ToolRegistry:
    """工具注册表 — 启动时加载，常驻内存。

    来源: 内置工具 / entry_points 插件 / 用户自定义目录
    存储 BaseTool 实例（而非 ToolMeta），每个工具自包含元数据 + 执行逻辑。
    """

    def __init__(self) -> None:
        self._tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> None:
        self._tools[tool.name] = tool
        logger.debug("Registered tool: %s", tool.name)

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def unregister_by_prefix(self, prefix: str) -> int:
        """注销所有以 ``prefix`` 开头的工具，返回移除数量。

        用于动态工具（如 MCP ``mcp_{server}_{tool}``）的热更新：先整体移除，
        再按最新 schema 重建，避免残留已下线工具。
        """
        names = [n for n in self._tools if n.startswith(prefix)]
        for n in names:
            del self._tools[n]
        return len(names)

    def unregister_by_source(self, source: str) -> int:
        """注销所有 ``ToolMeta.source`` 等于给定值的工具，返回移除数量。

        动态工具热更新的正确判据：MCP 适配器一律 ``source="mcp"``，而按前缀
        （``mcp_``）匹配会把同前缀的常驻工具（如元工具 ``mcp_tools``）一并误删。
        按来源判定与命名约定解耦，静态注册的 builtin 工具不受影响。
        """
        names = [n for n, t in self._tools.items() if t.meta.source == source]
        for n in names:
            del self._tools[n]
        return len(names)

    def list_names(self) -> list[str]:
        """返回已注册工具名（含未启用），用于依赖校验/前缀枚举。"""
        return list(self._tools)

    def get(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    def get_all(self) -> list[BaseTool]:
        return [t for t in self._tools.values() if t.enabled]

    def get_by_names(self, names: list[str]) -> list[BaseTool]:
        return [self._tools[n] for n in names if n in self._tools and self._tools[n].enabled]

    def get_by_category(self, category: str) -> list[BaseTool]:
        return [t for t in self._tools.values() if t.category == category and t.enabled]

    def discover_from_entry_points(self, group: str = "crescent.tools") -> list[BaseTool]:
        """通过 entry_points 发现插件工具。

        entry_points 应指向 BaseTool 子类或返回 BaseTool 实例的工厂函数。
        """
        discovered: list[BaseTool] = []
        try:
            eps = importlib.metadata.entry_points(group=group)
            for ep in eps:
                try:
                    obj = ep.load()
                    # BaseTool 子类 → 实例化
                    if isinstance(obj, type) and issubclass(obj, BaseTool):
                        instance = obj()
                        self.register(instance)
                        discovered.append(instance)
                    # BaseTool 实例
                    elif isinstance(obj, BaseTool):
                        self.register(obj)
                        discovered.append(obj)
                    # 工厂函数
                    elif callable(obj):
                        result = obj()
                        if isinstance(result, BaseTool):
                            self.register(result)
                            discovered.append(result)
                        elif isinstance(result, list):
                            for item in result:
                                if isinstance(item, BaseTool):
                                    self.register(item)
                                    discovered.append(item)
                except Exception as e:
                    logger.warning("Failed to load tool entry point %s: %s", ep.name, e)
        except Exception as e:
            logger.debug("entry_points discovery failed: %s", e)
        return discovered

    def discover_from_directory(self, directory: str) -> list[BaseTool]:
        """扫描用户工具目录。

        模块应导出:
          - register_tools() -> list[BaseTool]
          - TOOL_CLASSES: list[type[BaseTool]]
        """
        discovered: list[BaseTool] = []
        dir_path = Path(directory)
        if not dir_path.is_dir():
            return discovered
        for py_file in dir_path.glob("*.py"):
            if py_file.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(py_file.stem, py_file)
                if spec and spec.loader:
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    if hasattr(module, "register_tools"):
                        tools = module.register_tools()
                        if isinstance(tools, list):
                            for t in tools:
                                if isinstance(t, BaseTool):
                                    self.register(t)
                                    discovered.append(t)
                    elif hasattr(module, "TOOL_CLASSES"):
                        classes = module.TOOL_CLASSES
                        if isinstance(classes, list):
                            for cls in classes:
                                if isinstance(cls, type) and issubclass(cls, BaseTool):
                                    instance = cls()
                                    self.register(instance)
                                    discovered.append(instance)
            except Exception as e:
                logger.warning("Failed to load tool from %s: %s", py_file, e)
        return discovered
