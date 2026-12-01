"""ListenerManager — 事件监听器统一管理器。

统一管理 ChannelListener 的生命周期。

设计文档: docs/设计文档/能力层_技能工具与插件.md §4
"""

from __future__ import annotations

import logging
import time
from typing import Any

from crescent.capability.extension.base_listener import BaseListener

logger = logging.getLogger(__name__)


class ListenerManager:
    """事件监听器统一管理器。

    职责:
        - 注册/注销 Listener（渠道 Listener 由 ChannelService 注册）
        - start_all() / stop_all() 统一管理生命周期
        - health_check() 定期检查运行状态，异常时自动重连

    调用链路:
        CrescentApp.startup()
        → ListenerManager.start_all()
        → 各 Listener.start() 后持续监听
        → 事件产生 ChannelMessage → SessionManager.process_input()
    """

    def __init__(self) -> None:
        self._listeners: dict[str, BaseListener] = {}  # name → instance

    # -- 注册 --

    def register(self, listener: BaseListener) -> None:
        """运行时注册新 Listener。"""
        self._listeners[listener.name] = listener
        logger.info("Registered listener: %s (type=%s)", listener.name, listener.listener_type)

    def unregister(self, name: str) -> None:
        """运行时注销 Listener（调用者应先 stop）。"""
        listener = self._listeners.pop(name, None)
        if listener and listener.is_running():
            logger.warning("Listener %s was still running when unregistered", name)

    # -- 生命周期管理 --

    async def start_all(self) -> None:
        """启动所有未运行的 Listener。"""
        for name, listener in self._listeners.items():
            if not listener.is_running():
                try:
                    await listener.start()
                    listener._started_at = time.monotonic()
                    logger.info("Started listener: %s", name)
                except Exception as e:
                    logger.error("Failed to start listener %s: %s", name, e)

    async def stop_all(self) -> None:
        """优雅停止所有 Listener。"""
        for name, listener in self._listeners.items():
            if listener.is_running():
                try:
                    await listener.stop()
                    listener._started_at = None
                    logger.info("Stopped listener: %s", name)
                except Exception as e:
                    logger.error("Failed to stop listener %s: %s", name, e)

    async def restart(self, name: str) -> None:
        """重启指定 Listener。"""
        listener = self._listeners.get(name)
        if listener is None:
            return
        if listener.is_running():
            await listener.stop()
            listener._started_at = None
        await listener.start()
        listener._started_at = time.monotonic()
        logger.info("Restarted listener: %s", name)

    async def stop(self, name: str) -> bool:
        """停止指定 Listener，返回是否成功停止。"""
        listener = self._listeners.get(name)
        if listener is None:
            return False
        if listener.is_running():
            await listener.stop()
            listener._started_at = None
            logger.info("Stopped listener: %s", name)
        return True

    # -- 健康监控 --

    async def health_check(self) -> dict[str, dict[str, Any]]:
        """定期检查 Listener 运行状态，异常时自动重连。"""
        report: dict[str, dict[str, Any]] = {}
        for name, listener in self._listeners.items():
            status = "running" if listener.is_running() else "stopped"
            report[name] = {"status": status, "type": listener.listener_type}
            if not listener.is_running():
                # 尝试自动重连
                try:
                    await listener.start()
                    listener._started_at = time.monotonic()
                    report[name]["status"] = "reconnected"
                except Exception as e:
                    report[name]["status"] = "error"
                    report[name]["error"] = str(e)
        return report

    # -- 查询 --

    def list_listeners(self) -> list[dict[str, Any]]:
        """列出所有 Listener 及其状态。"""
        import time as _time

        def _uptime(listener: BaseListener) -> int:
            if not listener.is_running() or listener._started_at is None:
                return 0
            return max(0, int(_time.monotonic() - listener._started_at))

        return [
            {
                "name": listener.name,
                "type": listener.listener_type,
                "running": listener.is_running(),
                "event_count": getattr(listener, "_event_count", 0),
                "uptime": _uptime(listener),
            }
            for listener in self._listeners.values()
        ]

    def get_listener(self, name: str) -> BaseListener | None:
        """按名称获取 Listener 实例。"""
        return self._listeners.get(name)

    def get_channel_listeners(self) -> list[BaseListener]:
        """获取所有 ChannelListener 实例。"""
        return [ln for ln in self._listeners.values() if ln.listener_type == "channel"]
