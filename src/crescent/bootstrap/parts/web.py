"""WebStepsMixin — Web 层装配（Step 13）。

FastAPI 应用创建，并把全部组件作为 kwargs 注入路由层。方法体自 ``main.py`` 原样搬运。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


class WebStepsMixin:
    """Step 13：Web 应用。"""

    def _init_web(self) -> None:
        """Step 13: 初始化 Web 应用。"""
        logger.debug("[初始化] Step 13: 初始化 Web 应用")
        from crescent.web.app import WebApp

        web_app = WebApp()
        self._app = web_app.create(
            config=self._components["config_manager"],
            event_bus=self._components["event_bus"],
            **{
                k: v
                for k, v in self._components.items()
                if k not in ("config_manager", "event_bus")
            },
        )
        logger.info("Web 应用初始化完成")
