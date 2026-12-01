"""RoutingStepsMixin — 路由层装配（Step 11 – 11.5）。

IntentResolver / 斜杠指令系统 / SessionManager / 系统会话预热。
方法体自 ``main.py`` 原样搬运。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class RoutingStepsMixin:
    """Step 11 – 11.5：路由层与系统会话。"""

    def _init_routing_layer(self) -> None:
        """Step 11: 初始化路由层（IntentResolver + SessionManager）。"""
        logger.debug("[初始化] Step 11: 初始化路由层")
        from crescent.routing.intent_resolver import IntentResolver
        from crescent.routing.session_manager import SessionManager

        intent_config = self._components["config_manager"].get_intent_config()
        intent_resolver = IntentResolver(
            llm_engine=self._components["llm_engine"],
            config=intent_config,
        )

        # ── 斜杠指令系统 ──
        from crescent.core.slash_builtin import register_builtin_commands
        from crescent.core.slash_command import SlashCommandRegistry, SlashCommandResolver

        slash_registry = SlashCommandRegistry()
        register_builtin_commands(
            registry=slash_registry,
            config_manager=self._components["config_manager"],
            storage_manager=self._components["storage_manager"],
            # scheduler_agent 等晚于路由层初始化的组件在 handler 调用时经此懒取
            get_component=self._components.get,
        )
        slash_resolver = SlashCommandResolver(slash_registry)
        self._components["slash_registry"] = slash_registry
        self._components["slash_resolver"] = slash_resolver

        session_manager = SessionManager(
            intent_resolver=intent_resolver,
            task_queue=self._components["task_queue"],
            task_registry=self._components["task_registry"],
            storage_manager=self._components["storage_manager"],
            event_bus=self._components["event_bus"],
            llm_engine=self._components["llm_engine"],
            slash_resolver=self._components.get("slash_resolver"),
            stream_manager=self._components.get("stream_manager"),
            config_manager=self._components["config_manager"],
        )

        self._components.update(
            {
                "intent_resolver": intent_resolver,
                "session_manager": session_manager,
            }
        )
        logger.info("路由层初始化完成")

    def _init_system_sessions(self) -> None:
        """Step 11.5: 确保通用助手会话存在。

        通用助手是系统级唯一会话（固定 ID general_main），启动时即确保存在。
        渠道专属会话不在此预创建——仅当渠道实际收到消息时按需懒加载，
        避免配置了但未启用的渠道产生空会话出现在会话列表中。
        """
        import asyncio as _aio

        session_manager = self._components["session_manager"]
        try:
            _aio.run(session_manager._resolve_general_session())
            logger.info("[初始化] 通用助手会话就绪")
        except Exception as e:
            logger.warning("[初始化] 通用助手会话初始化失败: %s", e)
