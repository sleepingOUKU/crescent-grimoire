"""extension 子包 — Plugin 与 Listener 扩展体系。"""

from crescent.capability.extension.base_listener import BaseListener, EventCallback
from crescent.capability.extension.base_plugin import BasePlugin, HookContext
from crescent.capability.extension.channel_listener import ChannelListener
from crescent.capability.extension.listener_manager import ListenerManager
from crescent.capability.extension.mcp_client import MCPClient
from crescent.capability.extension.plugin_loader import PluginInfo, PluginLoader
from crescent.capability.extension.plugin_manager import PluginManager

__all__ = [
    "BasePlugin",
    "HookContext",
    "BaseListener",
    "EventCallback",
    "ChannelListener",
    "PluginManager",
    "PluginInfo",
    "PluginLoader",
    "ListenerManager",
    "MCPClient",
]
