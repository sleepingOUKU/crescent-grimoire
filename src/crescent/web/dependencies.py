"""FastAPI 依赖注入。

提供路由处理函数所需的共享组件实例。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from crescent.capability.context.context_manager import ContextManager
    from crescent.capability.extension.listener_manager import ListenerManager
    from crescent.capability.extension.mcp_client import MCPClient
    from crescent.capability.extension.plugin_manager import PluginManager
    from crescent.capability.knowledge.knowledge_manager import KnowledgeManager
    from crescent.capability.skill.skill_manager import SkillManager
    from crescent.capability.tool.tool_manager import ToolManager
    from crescent.channels.loader import ChannelLoader
    from crescent.channels.service import ChannelService
    from crescent.core.config_manager import ConfigManager
    from crescent.core.event_bus import EventBus
    from crescent.core.llm_engine import LLMEngine
    from crescent.core.usage_tracker import UsageTracker
    from crescent.execution.approval_manager import ApprovalManager
    from crescent.execution.customer_input_manager import CustomerInputManager
    from crescent.execution.task_queue import TaskQueue
    from crescent.execution.task_registry import TaskRegistry
    from crescent.io.notification_manager import NotificationManager
    from crescent.io.scheduler_agent import SchedulerAgent
    from crescent.routing.session_manager import SessionManager
    from crescent.storage.image_storage import ImageStorage
    from crescent.storage.storage_manager import StorageManager
    from crescent.web.stream_manager import StreamRequestManager
    from crescent.web.websocket import WebSocketManager


class AppDependencies:
    """应用依赖容器。

    在 WebApp.create() 中初始化，通过 FastAPI Depends 注入到路由。
    组件通过 __getattr__ 动态访问，IDE 类型提示由 TYPE_CHECKING 块提供。
    """

    if TYPE_CHECKING:
        session_manager: SessionManager
        task_queue: TaskQueue
        task_registry: TaskRegistry
        storage_manager: StorageManager
        image_storage: ImageStorage
        config_manager: ConfigManager
        event_bus: EventBus
        llm_engine: LLMEngine
        usage_tracker: UsageTracker
        skill_manager: SkillManager
        tool_manager: ToolManager
        plugin_manager: PluginManager
        listener_manager: ListenerManager
        notification_manager: NotificationManager
        scheduler_agent: SchedulerAgent
        context_manager: ContextManager
        channel_loader: ChannelLoader
        channel_service: ChannelService
        ws_manager: WebSocketManager
        approval_manager: ApprovalManager
        customer_input_manager: CustomerInputManager
        stream_manager: StreamRequestManager
        mcp_client: MCPClient
        knowledge_manager: KnowledgeManager

    def __init__(self, **components: object) -> None:
        self._components = components

    def __getattr__(self, name: str) -> object:
        try:
            return self._components[name]
        except KeyError:
            raise AttributeError(f"No component: {name}") from None

    def get(self, name: str, default: object = None) -> object:
        """安全获取组件，不存在时返回 default。"""
        return self._components.get(name, default)


# FastAPI Depends 辅助函数
_global_deps: AppDependencies | None = None


def set_deps(deps: AppDependencies) -> None:
    """设置全局依赖实例。"""
    global _global_deps
    _global_deps = deps


def get_deps() -> AppDependencies:
    """获取全局依赖实例（FastAPI Depends 注入点）。"""
    if _global_deps is None:
        raise RuntimeError("AppDependencies not initialized")
    return _global_deps
