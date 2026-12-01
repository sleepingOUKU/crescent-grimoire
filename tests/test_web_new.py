"""Web 层装配测试 — REST 路由可导入性 + 应用装配冒烟。

WebSocketManager 与事件桥接的行为测试在 `tests/test_websocket.py`：旧版本文件重复
覆盖同一批对象，而且用的是早已重构掉的 `WSEventBridge` 类（现为模块级
`setup_ws_event_bridge(event_bus, ws_manager)`），于是 3 条用例抛 ImportError 永久
skip，另有一批「对一个 AsyncMock 调一次再断言它被调过」的零覆盖用例。这里只保留
本文件独有的职责：路由模块的导入回归，以及 `create()` 之后的应用装配结果。
"""

from __future__ import annotations

import importlib

import pytest


class TestRESTAPIFramework:
    """REST 路由模块可导入性 + 应用装配冒烟。"""

    ROUTER_MODULES = [
        "crescent.web.routers.conversation",
        "crescent.web.routers.tasks",
        "crescent.web.routers.memory",
        "crescent.web.routers.skills",
        "crescent.web.routers.tools",
        "crescent.web.routers.schedules",
        "crescent.web.routers.config",
        "crescent.web.routers.system",
    ]

    @pytest.mark.parametrize("module", ROUTER_MODULES)
    def test_import_router(self, module: str):
        """任一 REST 路由模块导入失败即为回归（旧版把它 skip 掉，等于永不报警）。"""
        assert importlib.import_module(module) is not None

    def test_ws_route_registered(self, app_with_config):
        """初始化后的应用应在 /ws 暴露 WebSocket 端点。"""
        paths = {getattr(route, "path", None) for route in app_with_config._app.routes}
        assert "/ws" in paths
