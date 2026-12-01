"""ChannelListener — IM 渠道监听器基类。

继承 BaseListener，增加 send_message() 双向通信能力。
负责接收 IM 平台消息（normalize_message）并发送回复（send_message）。

所有渠道特有逻辑（线程模型、消息格式、API 调用、配置写入）
全部封装在渠道子类内部，核心系统仅通过本基类接口交互。

设计文档: docs/设计文档/渠道体系.md
"""

from __future__ import annotations

import abc
from typing import TYPE_CHECKING, Any

from crescent.capability.extension.base_listener import BaseListener
from crescent.models.media import (
    FileCapabilities,
    FileSpec,
    FileTarget,
    SendFileErrorCode,
    SendFileResult,
)
from crescent.models.message import ChannelMessage, ChannelResponse

if TYPE_CHECKING:
    from crescent.channels.context import ChannelContext


class ChannelListener(BaseListener):
    """IM 渠道监听器（QQ / 微信 / 钉钉 / 飞书等）。

    listener_type 固定为 "channel"。
    子类须实现 start / stop / send_message / normalize_message。

    共享服务通过 context 属性访问（config_manager / event_bus 等），
    无需外部对特定渠道做单独注入。
    """

    listener_type: str = "channel"
    channel_type: str = ""  # "qq" | "wechat" | "dingtalk" | "feishu" | "web"

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        context: ChannelContext | None = None,
    ) -> None:
        super().__init__(config)
        self._context = context

    # -- 共享服务上下文 --

    @property
    def context(self) -> ChannelContext | None:
        """渠道共享服务上下文（config_manager / event_bus / data_dir）。"""
        return self._context

    # -- 配置热更新 --

    def update_config(self, config: dict[str, Any]) -> None:
        """配置热更新（由 ChannelService 调用，替代直接写 _config）。

        Args:
            config: 新的完整配置字典（含 enabled / config 等字段）。
        """
        self._config = config
        self.on_config_updated(config)

    def on_config_updated(self, config: dict[str, Any]) -> None:
        """配置更新钩子（子类可覆写以响应配置变化）。"""

    # -- 文件发送（可选能力） --

    async def send_file(self, spec: FileSpec, target: FileTarget) -> SendFileResult:
        """向 IM 平台发送文件。非抽象默认实现：不支持的渠道返回 UNSUPPORTED_CHANNEL，
        存量/新渠道不实现也不会破坏（区别于 send_message 的 abstractmethod）。
        """
        return SendFileResult(
            success=False,
            error=f"渠道 {self.channel_type} 不支持发送文件",
            error_code=SendFileErrorCode.UNSUPPORTED_CHANNEL,
            fallback_hint="可告知用户到 Web 端获取文件",
        )

    def file_capabilities(self) -> FileCapabilities:
        """声明渠道文件发送能力（供 send_file 工具预检）。默认空能力。"""
        return FileCapabilities()

    # -- 消息投递 --

    @abc.abstractmethod
    async def send_message(self, response: ChannelResponse) -> None:
        """向 IM 平台发送回复消息。"""
        ...

    # -- 消息标准化 --

    @abc.abstractmethod
    def normalize_message(self, raw: Any) -> ChannelMessage | None:
        """将 IM 平台原始消息转为统一的 ChannelMessage。

        Args:
            raw: IM 平台原始消息对象（类型由具体实现决定）。

        Returns:
            标准化后的 ChannelMessage，若消息不可处理则返回 None。
        """
        ...
