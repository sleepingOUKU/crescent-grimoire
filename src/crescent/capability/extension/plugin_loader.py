"""PluginLoader — 插件文件夹发现与动态加载。

插件以**文件夹**为单位存放（对齐渠道插件约定）：

    <plugins_dir>/<plugin_id>/
        __init__.py      # 元信息（__plugin_name__ / __plugin_description__ / __plugin_version__）
        plugin.py        # 导出 get_plugin_class()（返回 BasePlugin 子类）
        plugin.json      # 可选清单，优先级高于 __init__.py 元信息
        ...              # 插件任意私有模块

支持三种来源：
    1. 文件系统内置目录（source="builtin"）— src/crescent/plugins/
    2. 文件系统用户目录（source="user"）— data/plugins/（可运行时放入新文件夹）
    3. entry_points 已安装第三方包（source="plugin"）— 兼容保留

运行时加载不依赖 ``pip install``：直接对目标文件夹做 ``spec_from_file_location``，
模块别名带来源前缀，卸载/重载时按前缀清理 ``sys.modules``，因此热重载可拿到最新源码。

设计文档: docs/设计文档/能力层_技能工具与插件.md §3.3
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import logging
import re
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from crescent.capability.extension.base_plugin import BasePlugin

logger = logging.getLogger(__name__)

PLUGIN_ENTRY_FILE = "plugin.py"
PLUGIN_MANIFEST_FILE = "plugin.json"
PLUGIN_PACKAGE_INIT = "__init__.py"

SOURCE_BUILTIN = "builtin"
SOURCE_USER = "user"
SOURCE_ENTRY_POINT = "plugin"

# 运行时插件模块别名前缀（卸载/重载时按前缀清理 sys.modules）
_ALIAS_PREFIX = "_crescent_runtime_plugin_"
_ALIAS_SAFE_RE = re.compile(r"[^0-9a-zA-Z_]")


_BUILTIN_PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins"


def default_plugin_directories() -> list[tuple[Path, str]]:
    """默认插件搜索目录：(目录, 来源标签) 列表，后者覆盖前者。"""
    from crescent.core.paths import plugins_dir

    return [
        (_BUILTIN_PLUGIN_DIR, SOURCE_BUILTIN),
        (plugins_dir(), SOURCE_USER),
    ]


@dataclass
class PluginInfo:
    """插件元信息（发现阶段无需导入插件代码即可获得）。"""

    plugin_id: str
    name: str
    description: str = ""
    version: str = "0.1.0"
    source: str = SOURCE_BUILTIN
    path: Path | None = None
    entry_file: str = PLUGIN_ENTRY_FILE
    loaded: bool = False
    error: str = ""
    entry_point: Any = field(default=None, repr=False, compare=False)
    module_alias: str = ""
    #: 由 plugin.json / __init__.py 显式声明的字段名（类属性不再覆盖这些字段）
    declared: set[str] = field(default_factory=set, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """转换为 API 友好的字典。"""
        return {
            "id": self.plugin_id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "source": self.source,
            "path": str(self.path) if self.path else "",
            "entry_file": self.entry_file,
            "loaded": self.loaded,
            "error": self.error,
        }


class PluginLoader:
    """插件目录扫描器 + 动态导入器。

    与 :class:`PluginManager` 分工：本类只负责“发现 + 导入类”，
    实例化、注册、钩子触发由 PluginManager 负责。
    """

    def __init__(
        self,
        directories: Sequence[tuple[Path | str, str]] | None = None,
    ) -> None:
        self._directories: list[tuple[Path, str]] = [
            (Path(p).expanduser(), source)
            for p, source in (
                directories if directories is not None else default_plugin_directories()
            )
        ]
        self._infos: dict[str, PluginInfo] = {}

    # -- 目录管理 --

    @property
    def directories(self) -> list[Path]:
        """返回所有插件容器目录。"""
        return [path for path, _ in self._directories]

    def all_infos(self) -> list[PluginInfo]:
        """返回最近一次发现得到的全部插件信息。"""
        return list(self._infos.values())

    def get(self, plugin_id: str) -> PluginInfo | None:
        """按插件 ID（文件夹名）或名称获取插件信息。"""
        info = self._infos.get(plugin_id)
        if info is not None:
            return info
        for candidate in self._infos.values():
            if candidate.name == plugin_id:
                return candidate
        return None

    # -- 发现 --

    def discover_all(self) -> list[PluginInfo]:
        """扫描 entry_points 与所有插件目录，返回插件信息列表。

        同名插件以后出现的目录为准（默认顺序：内置 → 用户目录），
        便于用户目录覆盖内置插件。
        """
        self._infos = {}
        self._discover_entry_points()
        for directory, source in self._directories:
            self._discover_directory(directory, source)
        logger.info(
            "发现 %d 个插件: %s",
            len(self._infos),
            sorted(self._infos),
        )
        return list(self._infos.values())

    def _discover_entry_points(self) -> None:
        """从 entry_points (crescent.plugins) 发现已安装的第三方插件。"""
        try:
            import importlib.metadata as metadata
        except ImportError:  # pragma: no cover - Python < 3.8 兼容分支
            import importlib_metadata as metadata

        try:
            for ep in metadata.entry_points(group="crescent.plugins"):
                self._infos[ep.name] = PluginInfo(
                    plugin_id=ep.name,
                    name=ep.name,
                    description=f"entry_points 插件: {ep.name}",
                    source=SOURCE_ENTRY_POINT,
                    entry_point=ep,
                )
        except Exception as e:  # pragma: no cover - 元数据异常时静默降级
            logger.warning("从 entry_points 发现插件失败: %s", e)

    def _discover_directory(self, directory: Path, source: str) -> list[PluginInfo]:
        """扫描单个容器目录下的插件文件夹。"""
        found: list[PluginInfo] = []
        if not directory.is_dir():
            return found

        for item in sorted(directory.iterdir()):
            if not item.is_dir() or item.name.startswith((".", "_")):
                continue
            if not (item / PLUGIN_ENTRY_FILE).exists() and not (
                item / PLUGIN_PACKAGE_INIT
            ).exists():
                continue
            info = self._build_info(item, source)
            self._infos[info.plugin_id] = info
            found.append(info)
            logger.debug("发现插件文件夹: %s (%s)", info.plugin_id, source)
        return found

    def register_plugin_path(self, path: Path | str, source: str = SOURCE_USER) -> PluginInfo:
        """把单个插件文件夹登记为可加载插件（运行时新增目录用）。

        Raises:
            NotADirectoryError: 路径不是目录。
            FileNotFoundError: 目录内缺少入口文件。
        """
        plugin_dir = Path(path).expanduser().resolve()
        if not plugin_dir.is_dir():
            raise NotADirectoryError(f"插件目录不存在: {plugin_dir}")
        if not (plugin_dir / PLUGIN_ENTRY_FILE).exists() and not (
            plugin_dir / PLUGIN_PACKAGE_INIT
        ).exists():
            raise FileNotFoundError(f"插件目录缺少入口文件 {PLUGIN_ENTRY_FILE}: {plugin_dir}")

        info = self._build_info(plugin_dir, source)
        self._infos[info.plugin_id] = info
        return info

    def refresh_info(self, info: PluginInfo) -> PluginInfo:
        """重新读取插件文件夹的清单/元信息（热重载前调用）。"""
        if info.path is None:
            return info
        fresh = self._build_info(info.path, info.source)
        # 保留 entry_point 句柄（文件系统插件为 None）
        fresh.entry_point = info.entry_point
        self._infos[fresh.plugin_id] = fresh
        return fresh

    # -- 元信息读取（不执行插件代码） --

    @staticmethod
    def _read_manifest(path: Path) -> dict[str, Any]:
        manifest_file = path / PLUGIN_MANIFEST_FILE
        if not manifest_file.exists():
            return {}
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning("读取插件清单失败 %s: %s", manifest_file, e)
            return {}

    @staticmethod
    def _read_init_metadata(path: Path) -> dict[str, str]:
        """用 AST 静态解析 __init__.py 中的元信息，避免执行插件代码。"""
        init_file = path / PLUGIN_PACKAGE_INIT
        if not init_file.exists():
            return {}
        key_map = {
            "__plugin_name__": "name",
            "__plugin_description__": "description",
            "__plugin_version__": "version",
        }
        meta: dict[str, str] = {}
        try:
            tree = ast.parse(init_file.read_text(encoding="utf-8"))
        except Exception:
            return meta

        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Name) or target.id not in key_map:
                    continue
                try:
                    value = ast.literal_eval(node.value)
                except Exception:
                    continue
                if isinstance(value, str):
                    meta[key_map[target.id]] = value
        return meta

    def _build_info(self, path: Path, source: str) -> PluginInfo:
        manifest = self._read_manifest(path)
        meta = self._read_init_metadata(path)
        entry_file = str(manifest.get("entry") or PLUGIN_ENTRY_FILE)

        # 显式声明的字段优先于插件类属性（类属性只做兜底补齐）
        declared: set[str] = set()
        for key in ("name", "description", "version"):
            if manifest.get(key) or meta.get(key):
                declared.add(key)

        info = PluginInfo(
            plugin_id=path.name,
            name=str(manifest.get("name") or meta.get("name") or path.name),
            description=str(manifest.get("description") or meta.get("description") or ""),
            version=str(manifest.get("version") or meta.get("version") or "0.1.0"),
            source=source,
            path=path,
            entry_file=entry_file,
        )
        info.declared = declared
        return info

    # -- 动态导入 --

    def _alias_for(self, info: PluginInfo) -> str:
        safe_id = _ALIAS_SAFE_RE.sub("_", f"{info.source}_{info.plugin_id}")
        return f"{_ALIAS_PREFIX}{safe_id}"

    @staticmethod
    def _purge_modules(alias: str) -> None:
        """清理别名对应的模块及其子模块，使下次导入重新执行源码。"""
        for name in list(sys.modules):
            if name == alias or name.startswith(alias + "."):
                sys.modules.pop(name, None)

    def purge(self, info: PluginInfo) -> None:
        """卸载插件模块（不删文件），供热重载/卸载使用。

        同时清理插件的 ``__pycache__``：Python 的 .pyc 校验只看源文件 mtime(秒)
        与大小，源码在同秒内被改成同样长度时会被判定缓存有效而拿到旧代码。
        热重载要读取最新源码，因此这里直接丢弃字节码缓存。
        """
        self._purge_modules(info.module_alias or self._alias_for(info))
        if info.path is not None:
            cache_dir = info.path / "__pycache__"
            if cache_dir.is_dir():
                shutil.rmtree(cache_dir, ignore_errors=True)

    def load_plugin_class(self, info: PluginInfo) -> type[BasePlugin]:
        """导入插件文件夹并返回插件类。

        约定解析顺序：
            1. ``plugin.py`` 中的 ``get_plugin_class()``
            2. 包 ``__init__.py`` 中的 ``get_plugin_class()``
            3. 模块中直接定义的 BasePlugin 子类

        Raises:
            FileNotFoundError: 缺少入口文件。
            ImportError: 无法构建导入 spec。
            TypeError: get_plugin_class() 未返回 BasePlugin 子类。
        """

        if info.entry_point is not None:
            plugin_class = self._coerce_plugin_class(info.entry_point.load(), info)
            self._apply_class_metadata(info, plugin_class)
            return plugin_class

        if info.path is None:
            raise ValueError(f"插件 {info.plugin_id} 缺少可加载路径")

        alias = self._alias_for(info)
        info.module_alias = alias
        self._purge_modules(alias)

        init_file = info.path / PLUGIN_PACKAGE_INIT
        entry_file = info.path / (info.entry_file or PLUGIN_ENTRY_FILE)
        if not entry_file.exists():
            if init_file.exists():
                entry_file = init_file
            else:
                raise FileNotFoundError(
                    f"插件 {info.plugin_id} 缺少入口文件: {info.entry_file}"
                )

        is_package = init_file.exists()
        spec = importlib.util.spec_from_file_location(
            alias,
            entry_file,
            submodule_search_locations=[str(info.path)] if is_package else None,
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"无法为插件 {info.plugin_id} 构建导入 spec: {entry_file}")

        module = importlib.util.module_from_spec(spec)
        sys.modules[alias] = module
        try:
            spec.loader.exec_module(module)
            factory = self._resolve_factory(info, module, alias, is_package)
            plugin_class = self._coerce_plugin_class(factory, info)
        except Exception:
            self._purge_modules(alias)
            raise

        self._apply_class_metadata(info, plugin_class)
        logger.debug("插件类已导入: %s -> %s", info.plugin_id, plugin_class.__name__)
        return plugin_class

    def _resolve_factory(
        self,
        info: PluginInfo,
        module: Any,
        alias: str,
        is_package: bool,
    ) -> Any:
        """从已执行模块中解析插件类（或工厂返回值）。"""
        from crescent.capability.extension.base_plugin import BasePlugin

        candidates: list[Any] = [module]
        if is_package:
            sub_name = Path(info.entry_file or PLUGIN_ENTRY_FILE).stem
            if sub_name and sub_name != Path(PLUGIN_PACKAGE_INIT).stem:
                try:
                    candidates.insert(0, importlib.import_module(f"{alias}.{sub_name}"))
                except ModuleNotFoundError:
                    logger.debug("插件 %s 无 %s 子模块，回退包 __init__", info.plugin_id, sub_name)

        for candidate in candidates:
            factory = getattr(candidate, "get_plugin_class", None)
            if callable(factory):
                return factory()

        for candidate in candidates:
            for obj in vars(candidate).values():
                if isinstance(obj, type) and issubclass(obj, BasePlugin) and obj is not BasePlugin:
                    return obj

        raise AttributeError(
            f"插件 {info.plugin_id} 未导出 get_plugin_class()，也未找到 BasePlugin 子类"
        )

    @staticmethod
    def _coerce_plugin_class(obj: Any, info: PluginInfo) -> type[BasePlugin]:
        from crescent.capability.extension.base_plugin import BasePlugin

        if isinstance(obj, BasePlugin):
            return type(obj)
        if isinstance(obj, type) and issubclass(obj, BasePlugin):
            return obj
        raise TypeError(
            f"插件 {info.plugin_id} 的 get_plugin_class() 未返回 BasePlugin 子类: {obj!r}"
        )

    @staticmethod
    def _apply_class_metadata(info: PluginInfo, plugin_class: type[BasePlugin]) -> None:
        """用插件类属性补全元信息（plugin.json / __init__.py 已声明的字段不覆盖）。"""
        class_name = getattr(plugin_class, "name", "") or ""
        if class_name and "name" not in info.declared:
            info.name = class_name
        class_desc = getattr(plugin_class, "description", "") or ""
        if class_desc and "description" not in info.declared:
            info.description = class_desc
        class_version = getattr(plugin_class, "version", "") or ""
        if class_version and "version" not in info.declared:
            info.version = class_version
