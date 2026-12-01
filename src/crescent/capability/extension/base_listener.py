"""BaseListener — 事件监听器基类。

Listener 是主动运行的常驻服务，持续监听外部事件源，
在条件满足时产生 ChannelMessage 送入 SessionManager。

设计文档: docs/设计文档/能力层_技能工具与插件.md §4
"""

from __future__ import annotations

import abc
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from crescent.models.message import ChannelMessage

# 事件回调签名：接收 ChannelMessage，返回 None
EventCallback = Callable[[ChannelMessage], Awaitable[None]]

logger = logging.getLogger(__name__)


class BaseListener(abc.ABC):
    """所有 Listener 的抽象基类。

    子类须实现 start / stop / is_running，并设置 name 和 listener_type。

    生命周期: stopped → starting → running → stopped
                                      ↘ error → running (自动重连)
                                              → stopped (重连失败超限)
    """

    name: str = ""
    listener_type: str = ""  # "channel"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self._config: dict[str, Any] = config or {}
        self._callbacks: list[EventCallback] = []
        self._running: bool = False
        self._started_at: float | None = None  # time.monotonic() 启动时刻
        self._event_count: int = 0

    # -- 生命周期 --

    @abc.abstractmethod
    async def start(self) -> None:
        """建立连接、启动监听循环。"""
        ...

    @abc.abstractmethod
    async def stop(self) -> None:
        """断开连接、清理资源。"""
        ...

    def is_running(self) -> bool:
        """当前是否正在运行。"""
        return self._running

    # -- 事件回调 --

    def on_event(self, callback: EventCallback) -> None:
        """注册事件回调。事件发生时调用 callback 将 ChannelMessage 送入 SessionManager。"""
        self._callbacks.append(callback)

    def remove_callback(self, callback: EventCallback) -> None:
        """移除已注册的事件回调。"""
        self._callbacks = [cb for cb in self._callbacks if cb is not callback]

    async def _fire_event(self, message: ChannelMessage) -> None:
        """内部方法：触发所有已注册回调。"""
        self._event_count += 1
        for callback in self._callbacks:
            try:
                await callback(message)
            except Exception as e:
                logger.error("Listener %s callback failed: %s", self.name, e)
