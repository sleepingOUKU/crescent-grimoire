"""web 层 — FastAPI 应用、路由、WebSocket、模板、静态文件。"""

from crescent.web.app import WebApp
from crescent.web.dependencies import AppDependencies
from crescent.web.websocket import WebSocketManager

__all__ = [
    "WebApp",
    "AppDependencies",
    "WebSocketManager",
]
