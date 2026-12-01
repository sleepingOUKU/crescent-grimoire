"""渠道插件动态加载器。

通过 entry_points 和文件系统发现渠道插件，支持热插拔。
每个渠道插件需要提供：
1. plugin.py - 导出 get_channel_class() 和 get_config_schema()
2. config_schema.json - JSON Schema 定义配置表单
"""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from crescent.capability.extension.channel_listener import ChannelListener
    from crescent.channels.context import ChannelContext

logger = logging.getLogger(__name__)


class ChannelPluginInfo:
    """渠道插件元信息。"""

    def __init__(
        self,
        channel_id: str,
        module_name: str,
        name: str = "",
        description: str = "",
        version: str = "0.1.0",
    ) -> None:
        self.channel_id = channel_id
        self.module_name = module_name
        self.name = name or channel_id
        self.description = description
        self.version = version


class ChannelLoader:
    """渠道插件加载器。

    支持两种加载方式：
    1. 从 entry_points (crescent.channels) 加载已安装的 pip 包
    2. 从 channels/ 目录加载内置渠道（开发模式）
    """

    def __init__(self, channels_dir: Path | None = None) -> None:
        self._channels_dir = channels_dir
        self._loaded_plugins: dict[str, ChannelPluginInfo] = {}
        self._loaded_classes: dict[str, type[ChannelListener]] = {}
        self._config_schemas: dict[str, dict[str, Any]] = {}

    def discover_all(self) -> list[ChannelPluginInfo]:
        """发现所有可用的渠道插件。

        Returns:
            渠道插件元信息列表
        """
        self._loaded_plugins.clear()

        # 1. 从 entry_points 发现
        self._discover_from_entry_points()

        # 2. 从文件系统发现（开发模式）
        if self._channels_dir:
            self._discover_from_filesystem()

        logger.info(
            "发现 %d 个渠道插件: %s",
            len(self._loaded_plugins),
            list(self._loaded_plugins.keys()),
        )
        return list(self._loaded_plugins.values())

    def list_plugins(self) -> dict[str, ChannelPluginInfo]:
        """公开：返回已加载渠道插件映射的只读视图（channel_id → info）。"""
        return dict(self._loaded_plugins)

    def get_plugin(self, channel_id: str) -> ChannelPluginInfo | None:
        """公开：按 channel_id 获取渠道插件信息。"""
        return self._loaded_plugins.get(channel_id)

    def load_channel_class(self, channel_id: str) -> type[ChannelListener] | None:
        """加载指定渠道的 Listener 类。

        Args:
            channel_id: 渠道 ID，如 "wechat"

        Returns:
            ChannelListener 子类，失败返回 None
        """
        if channel_id in self._loaded_classes:
            return self._loaded_classes[channel_id]

        plugin = self._loaded_plugins.get(channel_id)
        if not plugin:
            logger.error("未找到渠道插件: %s", channel_id)
            return None

        try:
            # 导入模块
            module = importlib.import_module(plugin.module_name)

            # 调用 get_channel_class()
            if hasattr(module, "get_channel_class"):
                cls = module.get_channel_class()
                self._loaded_classes[channel_id] = cls
                logger.info("成功加载渠道类: %s -> %s", channel_id, cls.__name__)
                return cls
            else:
                logger.error("渠道模块 %s 缺少 get_channel_class() 函数", plugin.module_name)
                return None

        except Exception as e:
            logger.exception("加载渠道类失败 %s: %s", channel_id, e)
            return None

    def get_config_schema(self, channel_id: str) -> dict[str, Any]:
        """获取渠道的配置 Schema。

        Args:
            channel_id: 渠道 ID

        Returns:
            JSON Schema 字典
        """
        if channel_id in self._config_schemas:
            return self._config_schemas[channel_id]

        plugin = self._loaded_plugins.get(channel_id)
        if not plugin:
            return {}

        try:
            module = importlib.import_module(plugin.module_name)

            # 优先使用 get_config_schema() 函数
            if hasattr(module, "get_config_schema"):
                schema = module.get_config_schema()
                self._config_schemas[channel_id] = schema
                return schema

            # 回退：尝试加载 config_schema.json
            module_path = Path(module.__file__).parent if hasattr(module, "__file__") else None
            if module_path:
                schema_file = module_path / "config_schema.json"
                if schema_file.exists():
                    with open(schema_file, encoding="utf-8") as f:
                        schema = json.load(f)
                    self._config_schemas[channel_id] = schema
                    return schema

        except Exception as e:
            logger.warning("加载渠道配置 Schema 失败 %s: %s", channel_id, e)

        return {}

    def create_channel_instance(
        self,
        channel_id: str,
        config: dict[str, Any] | None = None,
        context: ChannelContext | None = None,
    ) -> ChannelListener | None:
        """创建渠道实例。

        Args:
            channel_id: 渠道 ID
            config: 配置字典
            context: 渠道共享服务上下文（ChannelContext）

        Returns:
            ChannelListener 实例，失败返回 None
        """
        cls = self.load_channel_class(channel_id)
        if not cls:
            return None

        try:
            instance = cls(config=config, context=context)
            logger.info("创建渠道实例成功: %s", channel_id)
            return instance
        except Exception as e:
            logger.exception("创建渠道实例失败 %s: %s", channel_id, e)
            return None

    def _discover_from_entry_points(self) -> None:
        """从 entry_points 发现渠道插件。"""
        try:
            import importlib.metadata as metadata
        except ImportError:
            import importlib_metadata as metadata

        try:
            entry_points = metadata.entry_points(group="crescent.channels")
            for ep in entry_points:
                channel_id = ep.name
                self._loaded_plugins[channel_id] = ChannelPluginInfo(
                    channel_id=channel_id,
                    module_name=ep.value.split(":")[0],
                    name=channel_id,
                    description=f"渠道插件: {channel_id}",
                )
                logger.debug("从 entry_points 发现渠道: %s -> %s", channel_id, ep.value)
        except Exception as e:
            logger.warning("从 entry_points 发现渠道失败: %s", e)

    def _discover_from_filesystem(self, channels_dir: Path | None = None) -> None:
        """从文件系统发现内置渠道（开发模式）。"""
        base_dir = channels_dir or self._channels_dir
        if not base_dir or not base_dir.exists():
            return

        for item in base_dir.iterdir():
            if not item.is_dir() or item.name.startswith("_"):
                continue

            # 检查是否有 plugin.py
            plugin_file = item / "plugin.py"
            if not plugin_file.exists():
                continue

            channel_id = item.name
            module_name = f"crescent.channels.{channel_id}.plugin"

            # 尝试读取基本信息
            name = channel_id
            description = ""
            version = "0.1.0"

            # 尝试从 __init__.py 或 plugin.py 中提取元信息
            init_file = item / "__init__.py"
            if init_file.exists():
                try:
                    spec = importlib.util.spec_from_file_location(
                        f"_meta_{channel_id}", str(init_file)
                    )
                    if spec and spec.loader:
                        meta_module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(meta_module)
                        if hasattr(meta_module, "__channel_name__"):
                            name = meta_module.__channel_name__
                        if hasattr(meta_module, "__channel_description__"):
                            description = meta_module.__channel_description__
                except Exception:
                    pass

            self._loaded_plugins[channel_id] = ChannelPluginInfo(
                channel_id=channel_id,
                module_name=module_name,
                name=name,
                description=description,
                version=version,
            )
            logger.debug("从文件系统发现渠道: %s (%s)", channel_id, module_name)
