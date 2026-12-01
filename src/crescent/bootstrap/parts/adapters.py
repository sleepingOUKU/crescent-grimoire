"""AdapterStepsMixin — 对外集成装配（Step 12 – 12.9）。

监听器与渠道编排 / 通知与调度 / 主动聊天 / MCP 工具 / 自动更新服务。
方法体自 ``main.py`` 原样搬运。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class AdapterStepsMixin:
    """Step 12 – 12.9：I/O 层、主动聊天、MCP、更新服务。"""

    def _init_io_layer(self) -> None:
        """Step 12: 初始化 I/O 层。"""
        logger.debug("[初始化] Step 12: 初始化 I/O 层")

        from crescent.capability.extension.listener_manager import ListenerManager
        from crescent.io.notification_manager import NotificationManager
        from crescent.io.scheduler_agent import SchedulerAgent

        listener_manager = ListenerManager()
        notification_manager = NotificationManager(
            listener_manager,
            self._components["event_bus"],
            storage_manager=self._components.get("storage_manager"),
        )
        scheduler_agent = SchedulerAgent(
            session_manager=self._components["session_manager"],
            storage_manager=self._components["storage_manager"],
        )

        self._components.update(
            {
                "listener_manager": listener_manager,
                "notification_manager": notification_manager,
                "scheduler_agent": scheduler_agent,
            }
        )

        # 将 scheduler_agent / approval_manager / customer_input_manager 注入 ToolContext extras
        tool_manager = self._components.get("tool_manager")
        if tool_manager:
            tool_manager._ctx.extras["scheduler_agent"] = scheduler_agent
            tool_manager._ctx.extras["event_bus"] = self._components["event_bus"]
            approval_mgr = self._components.get("approval_manager")
            if approval_mgr:
                tool_manager._ctx.extras["approval_manager"] = approval_mgr
            input_mgr = self._components.get("customer_input_manager")
            if input_mgr:
                tool_manager._ctx.extras["customer_input_manager"] = input_mgr

            # spawn_sub_tasks 已提升为执行原语，由 TaskAgent 直接处理，无需工厂注入

        # 通过 ChannelService 统一编排所有渠道（发现、实例化、回调注册、任务结果回投）
        from crescent.channels.service import ChannelService

        channel_service = ChannelService(
            session_manager=self._components["session_manager"],
            config_manager=self._components["config_manager"],
            event_bus=self._components["event_bus"],
            listener_manager=listener_manager,
            storage_manager=self._components.get("storage_manager"),
            image_storage=self._components.get("image_storage"),
        )
        self._components["channel_service"] = channel_service
        # send_file 工具经 extras 获取渠道服务（后置注入，与 scheduler_agent 同模式）
        if tool_manager:
            tool_manager._ctx.extras["channel_service"] = channel_service

        logger.info("I/O 层初始化完成")

    def _init_proactive_layer(self) -> None:
        """Step 12.5: 初始化主动聊天层。"""
        logger.debug("[初始化] Step 12.5: 初始化主动聊天层")
        from crescent.proactive.proactive_agent import ProactiveChatAgent

        proactive_agent = ProactiveChatAgent(
            session_manager=self._components["session_manager"],
            storage_manager=self._components["storage_manager"],
            config_manager=self._components["config_manager"],
            scheduler_agent=self._components.get("scheduler_agent"),
            memory_store=self._components.get("memory_store"),
        )
        self._components["proactive_agent"] = proactive_agent
        logger.info("主动聊天层初始化完成")

    def _init_mcp_client(self) -> None:
        """Step 12.7: 创建 MCP Client 实例（同步）。

        连接/工具发现是异步的，放在 ``start()`` 阶段的 ``_init_mcp_tools()``。
        这里提前建好实例是为了让它进入组件快照——Web 路由的依赖注入发生在
        ``initialize()`` 阶段，晚于此则 ``deps.get("mcp_client")`` 拿不到实例。

        同时注入工具运行时上下文（``ctx.extras["mcp_client"]``）：MCP 元工具
        （mcp_servers / mcp_tools / mcp_call）是常驻 builtin，晚于本步无从取客户端。
        在 MCP 未启用时也要注入，元工具才能给出「MCP 功能未启用」而非「未初始化」。

        并接上「工具集变化」回调：客户端在失败自愈（自动重连/原地刷新清单）后自行
        发现工具集变化，此时没有任何 Web 路由会去同步注册表，若不回调就会出现
        「mcp_tools 列出了新方法，mcp_call 却说未注册」的死结。
        """
        logger.debug("[初始化] Step 12.7: 创建 MCP Client")
        from crescent.capability.extension.mcp_client import MCPClient

        mcp_config = self._components["config_manager"].get("mcp", {}) or {}
        mcp_client = MCPClient(mcp_config)
        self._components["mcp_client"] = mcp_client

        tool_manager = self._components.get("tool_manager")
        if tool_manager is not None:
            tool_manager.set_extra("mcp_client", mcp_client)
            from crescent.capability.tool.mcp_bridge import sync_mcp_tools

            mcp_client.set_tools_changed_callback(
                lambda: sync_mcp_tools(tool_manager, mcp_client)
            )

    async def _init_mcp_tools(self) -> None:
        """Step 12.8: 初始化 MCP Client 并注册 MCP 工具。

        异步操作：连接 MCP 服务器、发现工具、注册到 ToolManager。
        """
        logger.debug("[初始化] Step 12.8: 初始化 MCP 工具")
        from crescent.capability.extension.mcp_client import MCPClient
        from crescent.capability.tool.mcp_bridge import sync_mcp_tools

        mcp_client = self._components.get("mcp_client")
        if mcp_client is None:
            # 兜底：未经 _init_mcp_client 时按旧路径创建
            mcp_config = self._components["config_manager"].get("mcp", {}) or {}
            mcp_client = MCPClient(mcp_config)
            self._components["mcp_client"] = mcp_client
            tool_manager = self._components.get("tool_manager")
            if tool_manager is not None:
                from crescent.capability.tool.mcp_bridge import sync_mcp_tools

                tool_manager.set_extra("mcp_client", mcp_client)
                mcp_client.set_tools_changed_callback(
                    lambda: sync_mcp_tools(tool_manager, mcp_client)
                )

        if not mcp_client.enabled:
            logger.info("MCP 服务未启用")
            return

        try:
            await mcp_client.initialize()
            tool_manager = self._components.get("tool_manager")
            if tool_manager:
                count = sync_mcp_tools(tool_manager, mcp_client)
                if count:
                    logger.info("MCP 工具已注册: %d 个工具", count)
                else:
                    logger.info("MCP 未发现可用工具")
        except Exception as e:
            logger.warning("MCP 初始化失败: %s", e)

    def _init_updater(self) -> None:
        """Step 12.9: 初始化自动更新服务。"""
        logger.debug("[初始化] Step 12.9: 初始化更新服务")
        from crescent.core.updater import UpdateService

        update_service = UpdateService(config_manager=self._components["config_manager"])
        self._components["update_service"] = update_service
        logger.info("更新服务初始化完成")
