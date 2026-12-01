"""DebugLoggerPlugin 插件包。

文件夹式插件约定：
    - ``plugin.py``  导出 get_plugin_class()（插件类入口）
    - ``plugin.json`` 插件清单（名称/描述/版本/入口文件）
    - 本文件中的 ``__plugin_*__`` 为兜底元信息（无清单时由 PluginLoader AST 静态读取）

元信息在**不执行插件代码**的前提下即可被 PluginLoader 发现，
因此插件页可以在加载前展示名称与描述。
"""

from crescent.plugins.debug_logger.plugin import DebugLoggerPlugin

__plugin_name__ = "debug_logger"
__plugin_description__ = "在每个钩子点打印详细日志，用于验证插件系统和钩子映射"
__plugin_version__ = "0.1.0"

__all__ = ["DebugLoggerPlugin"]
