"""Crescent Grimoire 内置插件目录（文件夹式插件）。

每个插件一个子文件夹：

    <plugin_id>/
        __init__.py      # 元信息（__plugin_name__ / __plugin_description__ / __plugin_version__）
        plugin.py        # 导出 get_plugin_class()
        plugin.json      # 可选清单（优先级高于 __init__.py 元信息）
        config_schema.json  # 可选，插件配置表单 Schema

由 ``PluginManager`` 从本目录自动发现，无需在 pyproject.toml 注册 entry_points。
用户自定义插件可放入 ``data/plugins/<plugin_id>/``，支持运行时热加载。
"""

from crescent.plugins.debug_logger import DebugLoggerPlugin

__all__ = ["DebugLoggerPlugin"]
